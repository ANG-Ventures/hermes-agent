# Ledger: parity slice 2, lane 08 (terminal-exec), card t_3fb9a858

Ours 387f58d33da3, theirs 2bd378ed1b8d (v0.23.0), base 818c13be1dc4. Conflict fingerprint reproduced with git 2.53.0: `24cfa78d...ceb53`. 20 of 20 files resolved, none left.

Method: all 20 files were merged from lint-normalised base and fork copies (R4 recipe, ruff 0.15.22, upstream's config, safe fixes only), then the remaining hunks (diff3, histogram) were resolved by hand. The function/class/import comparison under "Checks" covers every file.

## Files

| File | Choice | Why | Residual risk |
|---|---|---|---|
| agent/process_bootstrap.py | both | Upstream skips the routing proxy when it is outermost (#139687); fork skips when any layer is a `_SafeWriter`. Both tests kept. | none known |
| tests/tools/test_file_tools_live.py | union | Both sides added a class named `TestPatchV4A`; merged into one class so neither shadows the other (24 tests: 21 upstream + 3 fork). | not run |
| tools/code_kernel_remote.py | clean after normalising | Upstream changed only formatting. | none known |
| tools/environments/base_output.py | upstream structure + fork behaviour | Upstream's selector waiter replaces the fork's `poll()` loop (same fix, no FD_SETSIZE limit). The fork's `drain_error` loud marker is put back on waiter setup and wait failures. The EINTR branch went: `selectors` already absorbs it. | none known |
| tools/environments/ssh.py | union | Upstream's `persistent` and renamed `_passwordless_sudo_probe_supported`, plus fork `control_scope` / `log_file`. One explicit `check=False` for upstream's PLW1510. | see OPERATOR-DECISION 1 |
| tools/terminal_hints.py | clean after normalising | Upstream changed only formatting. | none known |
| tests/tools/test_ssh_environment.py | union | Fork classes and upstream's `TestRealSSHBackend` kept. 13 explicit `check=False` for upstream's PLW1510. | not run |
| tools/approval.py | upstream structure + fork behaviour | Fork had removed `_yolo_active` so that every gate honours `approvals.mode: off`. Upstream's version now also covers the unattended `-z` turn and has tests, so it is back. The four gates call a new `_gate_bypassed()` = fork's canonical check or `_yolo_active()`. `is_approval_bypass_active()` is NOT widened: it hands policy to codex's sandbox. `_yolo_active` is written as separate ifs because the fork's AST test forbids the combined expression outside the canonical helper. | none known |
| tools/code_execution_tool.py | clean after normalising | Fork facade re-exports lost their `noqa`; the reason stays as a comment. | needs `EXECUTE_CODE_UNTRUSTED_KEY` (FOLLOWUP 2) |
| tools/environments/local.py | union | Upstream's `run_env`, group ownership and identity strip; fork's `spawn_popen` (no fork on macOS), background QoS and kanban owner seal. | macOS spawn path not executed here (Linux host) |
| tools/memory_tool_store.py | union | Fork's rendered-pointer-file refusal runs first, then upstream's oversized-entry logic. Upstream's new `patch` goes through the same `_mutate`, so it is refused too. | none known |
| tools/terminal_tool_backends.py | union | Upstream `persistent` default and sandbox home; fork `sync_files`, `control_scope`, `log_file`. | see OPERATOR-DECISION 1 |
| tools/terminal_tool_guards.py | union | Upstream's trailing-`&` conversion and `locked_skill_block`; fork's home-deletion and pkill guards. `locked_skill_block` judges the cwd terminal_tool already resolved, like its neighbours (t_09df9eb7), instead of resolving it a second time. | none known |
| tools/terminal_tool_lifecycle.py | upstream deletion + union | The scratch-dir disk warning (`_disk_usage_cache`, `_check_disk_usage_warning`, `_scratch_paths`) was Singularity-only and left core in d99af4187b (R3), so the fork's cache-start fix has no subject. The reaper keeps both busy rules: fork's shared ssh master and upstream's `_calls_in_flight`. | none known |
| tools/environments/base.py | union | Upstream `persist_env` and pipe marker; fork shell scopes and GIT_* report. The pipe marker is stripped before the fork reads the cwd marker line. | none known |
| tools/terminal_tool_background.py | union + one repair | `durable_output` and `restore_login_path` are both passed. Repair: `terminal_tool` passes `completion_required=True` for bot DM delivery, but this function did not accept it on the fork tip, so that call raised TypeError. The parameter now exists and marks the session. | needs FOLLOWUP 1 |
| tools/environments/base_session_env.py | union | Fork's exclusions (`HERMES_KANBAN_*`, `HERMES_HOME`, browser control per R1) and digests; upstream's PIPESTATUS capture and `persist_env`. With persistence off nothing is published, which is treated like "no snapshot", so the git digests stay known. | none known |
| tools/code_kernel.py | union | Upstream's `spawn_owned` replaces the death pipe; fork's `HERMES_RPC_PARALLEL` kept. One `%` format became an f-string (UP031). | none known |
| tools/file_operations_search.py | upstream structure + fork behaviour | Upstream's capped stderr drain and skipped-path warnings; each stderr line still gets the fork's `rg: ` tag, which upstream's permission regex also needs. | none known |
| tools/terminal_tool.py | upstream structure + fork behaviour | See below. | see FOLLOWUPS 1, 3, 4 |

terminal_tool.py in detail:
- Upstream's `_call_in_flight` block now holds the fork's shell scope, once-resolved cwd, guards, spawn and executor-deadline clamp.
- A lone trailing `&` becomes a background call (upstream). The fork's messaging-turn refusals and caps apply to every other foreground call.
- Tool text: upstream's short version, with the fork's rule kept (collect bounded jobs with wait/log, not `notify=true`). The tool is named `process_manage`, its registered name, where the fork text said `process`.
- `_disk_warning_gb` and its constant are dropped with their subject (they had no caller outside one test).

## Registry features

- Row 2, delegated process completion preserves human route and execution ownership: survived in `tools/terminal_tool_background.py`. `spawn_background_process` still withholds notifications in a delegated child and records `completion_requested`; `_SUBAGENT_NOTIFY_NOTE`, `_stamp_gateway_routing` and `_stamp_routing_if_gateway` are unchanged. Its tests were not run (they import conflicted files of other lanes).
- Row 4, cron-subagent approval gate reads the ContextVar: survived. `tools/approval.py` lines 697 and 1047 call `_is_cron_approval_context`, which reads `_session_env("HERMES_CRON_SESSION")` in `tools/approval_context.py` (merged clean, not edited).

Moved function `_disk_usage_cache`: subject gone from core, dropped (see terminal_tool_lifecycle.py).

## Checks

- Markers: 0 of all four tokens in all 20 files. All 20 compile (Python 3.14).
- Names against both sides (functions, classes, methods, module names, imports): every fork-only and upstream-only name is present, except `errno` in base_output.py and `_disk_warning_gb` in terminal_tool.py, both explained above. New names: `_gate_bypassed`; `iter_wrapped_streams` moved to a top-level import. No duplicated names inside a file.
- Upstream's ruff config over the 20 results: clean.
- Every name the 20 files import from the tree, and every name other files import from them, exists in the staged tree.
- Name counts: `restore_login_path` and `durable_output` passed once each to `spawn_local`; `_gate_bypassed()` at 4 gates; `auto_backgrounded` passed once; one `TestPatchV4A`.
- extra_edits: none in this lane. No moved function of this lane landed in another file.
- Test files: `test_file_tools_live.py` NOT RUN, `test_ssh_environment.py` NOT RUN. Both import files that still hold markers.

Direct probes, not a test suite: 12 of 12 passed on Linux in a throwaway tree (these 20 files, upstream's side for the other conflicted files). Three fork-only names were stubbed and `durable_output` was dropped from the spawn call, because that tree's `process_registry.py` was upstream's. Covered: imports, stdio wrapping, local environment (exports, cwd, pipeline status, git report, persistence off, child shell scope), drain above fd 1024 and its failure marker, terminal_tool (foreground, trailing `&`, `completion_required`, over-cap promotion), approval gates, memory store, search, code kernel, ssh argument passing (no real ssh connection).

## Follow-ups for other lanes

- FOLLOWUP 1: tools/process_registry.py (lane 15) needs `spawn_local` to accept BOTH `durable_output` (fork) and `restore_login_path` (upstream), and must keep the fork names `_EXECUTOR_DEADLINE_MARGIN_S`, `wait_max_timeout`, `resolve_agent_notify_mode` and `ProcessSession.completion_required`. If either argument is missing, every local background command fails.
- FOLLOWUP 2: names this lane imports that exist on one side only. agent/tool_dispatch_helpers.py (lane 01) keeps fork `EXECUTE_CODE_UNTRUSTED_KEY`; cron/lifecycle_guard.py (lane 22) keeps fork `GATEWAY_LIFECYCLE_BLOCK_MARKER` and `scan_gateway_lifecycle_detail`; agent/redact.py (lane 23) takes upstream `redact_approval_display`.
- FOLLOWUP 3: tests/hermes_cli/test_terminal_limits_config.py needs the `_disk_warning_gb` / `DISK_USAGE_WARNING_THRESHOLD_GB` / `disk_warning_gb` assertions removed. hermes_cli/config.py and hermes_cli/config_defaults.py (lane 12) should drop `disk_warning_gb`, which now does nothing; if lane 12 keeps the key, keep the two config-map assertions.
- FOLLOWUP 4: tests/gateway/test_completion_silence_hint.py line 169 needs `"process(action"` changed to `"process_manage(action"`. The rule it pins is kept; only the tool name changed.

## Operator decisions

- OPERATOR-DECISION 1: `terminal.persistent_shell` was read but never used; exported variables always carried over. Upstream makes it work for ssh backends (default true, so no change by default). On the Studio only the chiron and tiresias profiles set it to false, and both use the local backend, so nothing changes for them today. If either runs over ssh (for example a kanban placement on a pool host), its exports stop carrying over between commands. Taken: upstream. To keep today's behaviour everywhere, set both to true.
- OPERATOR-DECISION 2: `TERMINAL_LOCAL_PERSISTENT` default goes from false to true. The old value was also unused, so the effective behaviour (exports carry over) is unchanged. I did not check whether any host sets this variable to false; one that does would now lose carry-over.
