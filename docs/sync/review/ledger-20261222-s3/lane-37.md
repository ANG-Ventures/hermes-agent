# Lane 37 (terminal), card t_8b1e76f1

14 files / 39 hunks resolved. The five old paths carry upstream's shim byte for byte; the fork's changes are in `terminal_backends/`.

## Files

| File | Choice | Residual risk |
|---|---|---|
| tools/terminal_tool.py | upstream structure; fork's one-time cwd resolution, GIT_* records, foreground caps, promotion notes, completion_required | needs the lane 27 FOLLOWUPs before any command runs |
| tools/environments/base.py, tools/environments/local.py | upstream shim; fork delta in terminal_backends/ | none known |
| tools/terminal_tool_backends.py, tools/credential_files.py, tools/terminal_tool_lifecycle.py | upstream shim; fork delta in terminal_backends/ | none known |
| terminal_backends/ssh.py | merged, D3 to D5 | a real remote host was not used, only the fake ssh of the tests |
| terminal_backends/environment_session_env.py | merged: upstream secret handoff, fork identity unset and git report | lane 50 parser FOLLOWUP |
| terminal_backends/environment_output.py | upstream, fork's drain-error record kept | none known |
| tools/terminal_tool_guards.py | both sides: fork's in-process script read, upstream's gateway_pid and hosted scope | needs lane 19's combined signature |
| tools/terminal_hints.py | upstream drops the 137 hint; fork's 124 text kept, with the current tool name process_manage | none known |
| tools/terminal_tool_result.py | both sides: device shell cwd, then the fork's git record | none known |
| tests/terminal_backends/test_ssh_environment.py | union; keepalive values and kill test updated for D3, D4 | none known |
| tests/tools/test_windows_native_support.py | union | none known |

Extra edits not in the lane table (nobody owned them; no pushed lane branch touched them at 01:25 PST): environment_foreground.py, local_secret_handoff.py, tools/spawn_nofork.py, agent/redact_cards.py, agent/shell_hooks_batch.py, gateway/overview_command.py and the test files in lane-37.json. The last three product files and most tests only change an import path.

## Fork behaviour carried, and the test that covers it

- Child snapshot released at child end; GIT_* per shell; guard judges the child's own shell: test_delegate_sibling_shell_isolation (lane 48 file).
- One directory listing at cleanup: test_local_cleanup_scoped_snapshot_listing.
- Kanban identity never in a snapshot: test_snapshot_execution_identity_leak.
- SSH group kill, placed-worker task and workspace, worker-session guard, runtime pidfiles: test_ssh_environment.
- Home-deletion guard sees earlier exports: test_terminal_home_deletion_guard.
- Workdir refusal inside the deadline, before the other guards: test_terminal_workdir_refusal_deadline.
- Local scripts read in process: test_terminal_guard_local_script_read.
- Background QoS for delegated children: test_delegated_child_qos (8 passed, 1 failed: BLOCKED-BY lane 27).
- Dispatched kanban workers spared by a tree kill: test_tree_kill_spares_kanban_workers (6 passed, 6 failed, 2 skipped on kanban and cron names other lanes own; not re-run).
- NO-GUARD: idle reaper keeps environments with a live foreground command or a shared ControlMaster (t_db3261ec): not run by this lane, no test named here.

## Decisions

- D1 Module moves: tools/environments/base.py -> terminal_backends/environment.py + environment_foreground.py (envs_with_live_foreground); local.py -> terminal_backends/local.py; delegated_child_qos.py moved beside it (no old path kept).
- D2 Per-child shell state: upstream's shell_state_scope / _task_snapshot_path is the one mechanism. Re-applied on it: snapshot released at child end, a child's cwd not published to the parent, GIT_* records keyed per shell, one directory listing at cleanup (t_57c86369). Dropped with their role taken over: shell_scope, _shell_scope, _scoped_snapshot_path, _delegate_shell_scope, call_shell_scope.
- D3 SSH kill: the fork's pidfile group kill (t_44017fbc, t_70090b16) stays the one mechanism, launched through upstream's launch_remote_kill, so a slow link cannot delay a timeout. Upstream's record_exec_group is not used by ssh. A kill waits up to 2 s for a pidfile not written yet.
- D4 SSH keepalive: upstream's ServerAliveInterval=5 / CountMax=2 (fork had 15 / 3).
- D5 SSH control directory: upstream's private directory; control_socket_path takes it, and without it computes the shared one.
- D6 The call's cwd is resolved once and judged by the guards as launched (t_09df9eb7). It is resolved again only when the environment was created after the first guard pass, and the guards then run again.
- D7 tools/spawn_nofork.py: pass_fds is now eligible for posix_spawn, because upstream passes secret descriptors on every local command. Without this macOS would fork the whole gateway again (t_afc525a2).
- D8 _terminal_deadline_floor respects the fork's messaging foreground cap.

## moved_functions (18)

- BaseEnvironment.fetch_file, _snapshot_script_kwargs, init_session, _wrap_command, execute: terminal_backends/environment.py.
- BaseEnvironment._extract_cwd_from_output, LocalEnvironment._extract_cwd_from_output: gone upstream (065f5abbb3c); the fork's git-state parsing is in _update_cwd and the marker parser.
- _inject_session_context_env (through bridge_session_env), _finalize_child_env, build_subprocess_env, _resolve_shell_init_files (explicit_only kept), LocalEnvironment._run_bash (spawn_popen, background QoS), LocalEnvironment.cleanup: terminal_backends/local.py.
- _kill_process_group_posix: still importable from terminal_backends.local; the fork's worker sparing is in the child snapshot it uses.
- _PROMOTED_NOTE_POLL_ONLY: now upstream's _PROMOTED_NOTE_WAIT_ONLY with the fork's text (wait cap).
- _SSH_KEYS, _build_ssh_env: terminal_backends/backends.py (control_scope, log_file).
- _cleanup_inactive_envs: terminal_backends/lifecycle.py (t_db3261ec).

## Registry features

- Row 80, bot DM background command carries completion_required: kept in tools/terminal_tool.py (_completion_required), needs the lane 27 FOLLOWUP to arrive. NO-GUARD here: not exercised against lane 27's file.

## Checks

No markers, all files compile, no duplicate definitions, no upstream name missing. Fork-only names missing are the D2 list.

Tests ran on msa2-3, one file per process, plain pytest in the scaffolded tree (not through the test gate) with test-only stand-ins for names other lanes must restore:

- Passed: test_ssh_environment (69 passed, 12 skipped), test_ssh_remote_kill 3, test_snapshot_secret_handoff 6, test_base_environment 35, test_delegate_child_shell_state 12, test_terminal_home_deletion_guard 8 (with the lane 50 patch), test_terminal_workdir_refusal_deadline 3, test_terminal_pre_guard_deadline 3, test_local_cleanup_scoped_snapshot_listing 2, test_snapshot_execution_identity_leak 7, test_local_env_plugin_strip 7.
- test_session_git_env 47 passed, 3 failed; test_session_git_config_env 25 passed, 32 failed: BLOCKED-BY lane 48 (agent.shell_hooks._serialize_payload).
- test_delegate_sibling_shell_isolation 42 passed, 14 failed with the adaptation above: BLOCKED-BY lanes 48, 49, 27, plus the two retired seed tests and the _scoped_snapshot_paths assertion.
- test_terminal_guard_local_script_read 6 passed, 11 failed: BLOCKED-BY lane 13: the failures read log strip_inert_heredoc_bodies() without the fork's python_semicolon_chain argument (lifecycle_guard was the fork's own file here, as a stand-in for lane 19).
- test_local_shell_init 8 passed, 2 failed, test_terminal_task_cwd 6 passed, 1 failed: BLOCKED-BY lane 27.
- test_windows_native_support: 4 failed, BLOCKED-BY the kanban lane (_worker_processes).
- test_process_registry_pty_kill: failed once (reader still alive after 15 s, host load high), 3 passed on a later run. Cause not established.
- test_spawn_nofork_hook::test_env_passed_through_exactly: 1 failed (HERMES_DISABLE_LAZY_INSTALLS added to the child env by the test tree); not chased.
- Not run or not collectable (other lanes' names): test_pkill_argorder_guard, test_completion_silence_hint, test_foreground_interrupt_rc130, test_refused_fork_stop_scope, test_terminal_background_real_local, the test_kanban_* files.

NO-GUARD: D7 on macOS (the native spawn tests skip on Linux). NO-GUARD: D8, no test covers the capped floor.

OPERATOR-DECISION: none.

## Follow-ups

- FOLLOWUP: agent/home_deletion_guard.py (lane 50) needs TWO changes, SAFETY: (a) line 801 import from approval.detection.shell_heredoc (the old module is gone and the guard then fails OPEN, silently); (b) snapshot_exports must skip upstream's new first snapshot line `__hermes_sgen=<n>`, or it returns {} and an earlier `export D=$HERMES_HOME/runtime` followed by `rm -rf "$D"` is allowed. In the loop, right after `head = seg[0]`: `if not out and len(seg) == 1 and (first := _assignment(head)) and first[0] == "__hermes_sgen": continue`. Proven in the staged tree: tests/tools/test_terminal_home_deletion_guard.py 6 passed/2 failed without (b), 8 passed with it.
- FOLLOWUP: agent/shell_hooks (lane 48) needs _terminal_session_cwd to return terminal_tool.tool_session_cwd(kwargs.get('task_id')): it looks up call_shell_scope with getattr(..., None), so a missing name silently gives a delegated child its PARENT's cwd. Also import SESSION_GIT_CONFIG_COVERAGE from terminal_backends.environment_session_env. get_session_git_env, get_session_git_cfg and current_env_git_id keep their signatures.
- FOLLOWUP: agent/subagents/spawn.py (lane 49) needs _release_child_handles to keep calling tools.terminal_tool.release_delegate_shell_scope(child._delegate_shell_key), and _delegate_shell_key = child_task_id. Without it one snapshot per child stays until cleanup (t_c14301d5).
- FOLLOWUP: tools/terminal_tool_background.py (lane 27) needs spawn_background_process to accept resolved_cwd: Optional[str]=None and completion_required: bool=False beside upstream's cwd_key, and to use resolved_cwd as given when it is not None. tools/terminal_tool.py passes resolved_cwd on EVERY background call: without it every background command fails with TypeError. completion_required carries registry row 80.
- FOLLOWUP: terminal_backends/process_registry.py (lane 27) needs wait_max_timeout and _EXECUTOR_DEADLINE_MARGIN_S (tools/terminal_tool.py imports both; without the margin every foreground call fails), background_prefix imported from terminal_backends.delegated_child_qos (moved here from tools/environments/), and shell init in the background launch through terminal_backends.local._resolve_shell_init_files(explicit_only=True) + _prepend_shell_init.
- FOLLOWUP: gateway/session_context.py (lane 34) needs bridge_session_env(env) kept (imported by terminal_backends/local.py; the import is inside a try, so a loss is silent and no HERMES_SESSION_* reaches a terminal child).
- FOLLOWUP: agent/delegation_context.py (lane 06) needs spare_dispatched_workers and KANBAN_OWNER_PID_ENV kept (terminal_backends/local.py and ssh.py). A loss makes the tree-kill snapshot empty.
- FOLLOWUP: cron/lifecycle_guard.py (lane 19) needs scan_gateway_lifecycle_detail to take BOTH read_remote_script_is_local (fork) and gateway_pid (upstream), and to keep GATEWAY_LIFECYCLE_BLOCK_MARKER, HOST_INTERPRETER_KILL_REJECTION and contains_host_interpreter_kill: tools/terminal_tool_guards.py uses all of them.
- FOLLOWUP: approval/detection/shell_heredoc.py (lane 13) needs inert_python_heredoc_bodies and the python_semicolon_chain argument of strip_inert_heredoc_bodies: the fork's lifecycle guard imports it, and without it the referenced-script walk falls back to the direct scan.
- FOLLOWUP: hermes_cli/kanban_headroom.py, kanban_worker_hosts.py and kanban_worker_ident_probe.py (lane 50): import from terminal_backends.ssh. control_socket_path, control_sockets, run_control_scope and _register_scope keep their names; control_socket_path gained an optional control_dir.
- FOLLOWUP: tests/tools/test_delegate_sibling_shell_isolation.py (lane 48) needs: _scoped_snapshot_path -> _task_snapshot_path; the _scoped_snapshot_paths assertions dropped (files are found by name now); shell_scope("child-a", None) -> terminal_backends.environment.shell_state_scope(("child-a",)); _delegate_shell_scope(x) is not None / is None -> _shell_state_chain(x) == ("child-a",) / == (); patch gateway.systemd_scope._is_supervised_gateway_process. The two seed tests test the fork's copy-the-seed step, which is gone: upstream sources the ancestor's snapshot read-only; tests/tools/test_delegate_child_shell_state.py replaces them.
- FOLLOWUP: hermes_cli/goal_judge_chain.py (lane 18) and agent/curator_shared.py (lane 22): tools.environments.local -> terminal_backends.local. Those lanes already edit the files, so they are not in this commit.
