# Lane 15 WIP notes (t_a548ce31). Drop this file on the final branch parity/s3/lane-15 (it needs lane-15.md + lane-15.json).

Base 3307790714c3, fingerprint cfc9b604 reproduced. ALL 16 lane files are resolved; no lane file is left.

## Resolved
- tools/builtin/files/search.py: upstream Searcher + fork heavy-root refusal, "rg: " stderr tagging (both transports), pcre2 detector and retry; row_mark kept.
- tools/builtin/files/operations.py: upstream + fork read-back check when no sha256, V4A no-header error, empty patch no-op; upstream's denied-target precheck kept.
- tools/builtin/files/tool.py: sibling write REFUSES write_file and patch (sibling_write_blocked), judged on upstream's current_version; pkill script guard.
- tools/AGENTS.md: fork stop rule (R3-5), detached units, admission; upstream's new paths.
- tools/connectors/{catalog_tool,tool}.py, tools/session_search_tool.py: upstream text, brand-neutral (fork #1682).
- utils/files.py: both functions; roundtrip_yaml_render uses upstream's _serialize_roundtrip_yaml.
- DELETED: tools/file_state.py, tools/file_operations_common.py, tests/tools/test_{file_operations,file_tools,search_error_guard,file_state_registry,file_tools_live,known_file_write_baseline}.py

## Extra edits
- tools/builtin/files/state.py: all 19 fork names (flock, published writer, sibling_write_conflict) around FileLedger; hosted scopes stay process-local.
- tools/builtin/files/models.py: LintResult.warnings.
- tools/builtin/files/lint.py (no owner): merged clean but called self._exec / _escape_shell_arg, which Linter lacks; now self.shell.
- utils/__init__.py (no owner): exports roundtrip_yaml_render (hermes_cli/config.py imports it from utils).
- NEW tests/tools/builtin/files/test_fork_file_tools.py: fork cases of the 6 deleted test files.
- Repointed: tests/tools/test_{pkill_argorder_guard,search_files_heavy_roots,search_files_pcre2_lookaround,file_operations_lint_shell}.py

## Tests (ci-box, scaffolded tree, the lane 50 line below applied locally)
- Passed: test_fork_file_tools 35; test_staleness 14; heavy_roots 17; pcre2_lookaround 23; lint_shell 20 (1 macOS skip); test_cwd 8; test_device_search 5; test_extract 9; test_lint 9.
- test_pkill_argorder_guard: 16 passed, 1 failed with a hand-added pkill_argorder_block. BLOCKED-BY lane 37 (without it: ImportError).
- RED, NOT DIAGNOSED: tests/tools/builtin/files/test_guards.py::test_live_write_guard_state_machine (10 others pass). Guess, unchecked: the model does not expect the fork's sibling_write_blocked refusal. Not run on upstream's own tree.
- test_old_rg_exit2_keeps_status_and_tags_stderr is red on base 3307790714c3 too (permission-only failure is a warning); the port asserts that, plus an os error 5 case.

## Left
1. Diagnose the test_guards red.
2. Not run: builtin/files/test_{patch,read,search}, e2e/core/security/test_workspace_escape, test_file_ops_single_roundtrip, connectors tests, test_session_search, test_tool_description_brand_leak, test_utils_atomic_roundtrip_yaml_save, test_config_set_preserves_comments, test_fuzzy_match, test_hosted_tilde_paths, test_config_store_writes.
3. Name comparison against both sides, duplicate-name check, lane-15.md, lane-15.json, final branch.

## FOLLOWUPS for the ledger
- lane 50: tools/file_operations_lint_shell.py line 19 imports LintResult from tools.builtin.files.models. Keep the module name: lint.py imports it.
- lane 37: tools/terminal_tool_guards.py keeps pkill_argorder_block; _blocked_json accepts blocked_by.
- lane 49: tools/delegate_detached.py:771, tools/delegation_unit_worker.py:307, tools/async_delegation_kanban.py:175, agent/subagents/spawn.py:117 import tools.builtin.files.state as file_state (they set FORCE_CROSS_PROCESS on it); same in test_delegate_detached_safety and test_async_delegation_kanban_runtime.
- agent/subagents/child_run.py:21: drop `from tools import file_state` (line 27 is the right one).
- agent/subagents/config.py keeps _get_detached_background and _get_background_runtime; agent/subagents/background.py keeps cross_process_active_count. state.py swallows a failure there, so losing them turns cross-process locking off silently.

# Run 2 (msa2-2), parked by the operator 2026-12-23 01:15 PST. Where this differs from the text above, this wins.

## Done
- test_guards.py::test_live_write_guard_state_machine was red because of my merge: the sibling refusal in tools/builtin/files/tool.py lacked upstream's key stale_write_blocked. It now carries stale_write_blocked and sibling_write_blocked. File: 11 passed.
- Name check (script names.py, attached to the card): no upstream name missing, no duplicate name in any resolved or new file. The only fork name not present is FileStateRegistry._sibling_conflict: its logic is FileLedger.decide() -> Refusal.SIBLING_WROTE plus sibling_write_conflict().
- Line check of the fork's changes to the 10 old tools/file_*.py files (lines.py, attached): every added line is in the new home verbatim or as its renamed form. I read the leftovers.
- All fork-added cases of the 6 deleted test files are in test_fork_file_tools.py (test_hermes_config_blocked_via_tilde_path is there as ..._through_the_home_spelling; test_replace_mode_calls_patch_replace and test_writes_content became test_handlers_pass_the_resolved_path_to_the_backend).

## Tests, run 2 (one file at a time, test gate, scaffolded tree)
- rc 0 tests/agent/lsp/test_backend_gate.py 2 passed in 0.47s
- rc 0 tests/agent/lsp/test_custom_servers.py 2 passed, 1 warning in 0.55s
- rc 0 tests/agent/lsp/test_diagnostics_field.py 3 passed in 0.67s
- rc 0 tests/agent/lsp/test_install_and_lint_fixes.py 4 passed in 0.49s
- rc 0 tests/agent/lsp/test_late_verdict_freshness.py 1 passed in 0.48s
- rc 0 tests/agent/lsp/test_shell_linter_lsp_skip.py 6 passed in 0.95s
- rc 0 tests/agent/test_file_safety_case_insensitive.py 3 passed, 4 skipped in 0.42s
- rc 0 tests/agent/test_file_safety_container_mirror.py 4 passed in 0.53s
- rc 0 tests/agent/test_file_safety_credentials.py 20 passed in 1.18s
- rc 0 tests/agent/test_file_safety_session_state.py 3 passed in 0.55s
- rc 0 tests/agent/test_file_safety_sibling_profiles.py 3 passed in 0.98s
- rc 1 tests/agent/test_inline_edit_persistence.py 10 failed, 1 passed in 13.06s
- rc 0 tests/agent/test_inline_session_search_profile.py 1 passed in 0.64s
- rc 0 tests/agent/test_proactive_prune_archive_durability.py 2 passed in 13.20s
- rc 0 tests/agent/test_proactive_prune_archive.py 10 passed in 2.00s
- rc 1 tests/agent/test_read_dedup_rewrite_boundaries.py 3 failed in 4.71s
- rc 0 tests/agent/test_verification_evidence.py 79 passed in 1.23s
- rc 4 tests/e2e/core/security/test_workspace_escape.py 
- rc 1 tests/hermes_cli/test_atomic_json_write.py 2 errors in 0.43s
- rc 1 tests/hermes_cli/test_atomic_yaml_write.py 2 errors in 0.44s
- rc 1 tests/hermes_cli/test_cli_save_config_value.py 3 errors in 0.45s
- rc 1 tests/hermes_cli/test_config_backend.py 42 errors in 0.95s
- rc 1 tests/hermes_cli/test_config_dotted_key_names.py 14 errors in 0.64s
- rc 1 tests/hermes_cli/test_config.py 4 skipped, 151 errors in 2.57s
- rc 1 tests/hermes_cli/test_config_same_tick_rewrite.py 3 errors in 0.47s
- rc 1 tests/hermes_cli/test_config_save_integrity.py 23 errors in 0.88s
- rc 1 tests/hermes_cli/test_config_set_preserves_comments.py 9 errors in 0.62s
- rc 1 tests/hermes_cli/test_config_store_writes.py 36 errors in 0.97s
- rc 1 tests/hermes_cli/test_connectors_cmd.py 6 errors in 0.61s
- rc 1 tests/hermes_cli/test_file_cache_same_tick_rewrite.py 7 errors in 0.54s
- rc 1 tests/hermes_cli/test_web_server_files.py 2 skipped, 57 errors in 2.75s
- rc 0 tests/test_atomic_json_writers_unified.py 6 passed in 0.39s
- rc 0 tests/tools/builtin/files/test_cwd.py 8 passed, 1 skipped in 3.45s
- rc 0 tests/tools/builtin/files/test_device_search.py 5 passed in 0.82s
- rc 0 tests/tools/builtin/files/test_extract.py 9 passed in 2.40s
- rc 0 tests/tools/builtin/files/test_fork_file_tools.py 35 passed in 9.68s
- rc 0 tests/tools/builtin/files/test_guards.py 11 passed in 11.18s
- rc 0 tests/tools/builtin/files/test_lint.py 9 passed, 1 skipped in 5.46s
- rc 0 tests/tools/builtin/files/test_patch.py 67 passed in 88.30s (0:01:28)
- rc 0 tests/tools/builtin/files/test_read.py 17 passed in 28.27s
- rc 0 tests/tools/builtin/files/test_search.py 30 passed, 3 skipped in 15.95s
- rc 0 tests/tools/builtin/files/test_staleness.py 14 passed in 5.22s
- rc 0 tests/tools/test_accretion_caps.py 3 passed in 0.98s
- rc 0 tests/tools/test_approval_sensitive_home_writes.py 146 passed in 2.65s
- rc 0 tests/tools/test_arg_coercion_union.py 14 passed in 2.11s
- rc 0 tests/tools/test_arg_validation.py 11 passed in 3.70s
- rc 2 tests/tools/test_async_delegation_kanban_runtime.py 1 error in 0.22s
- rc 0 tests/tools/test_code_execution_file_rpc.py 1 passed in 2.58s
- rc 0 tests/tools/test_config_write_identity_backends.py 2 passed in 0.72s
- rc 0 tests/tools/test_connector_accounts.py 13 passed in 1.54s
- rc 1 tests/tools/test_connector_approval_effect.py 6 failed, 131 passed in 17.54s
- rc 0 tests/tools/test_connector_dispatch_policy.py 5 passed in 2.22s
- rc 0 tests/tools/test_connector_effect_evidence.py 7 passed in 1.02s
- rc 0 tests/tools/test_connector_execute_account_guard.py 183 passed in 7.17s
- rc 0 tests/tools/test_connector_local_batches.py 5 passed in 2.84s
- rc 0 tests/tools/test_connectors_catalog.py 15 passed in 2.95s
- rc 0 tests/tools/test_connectors_contract.py 3 passed in 1.19s
- rc 0 tests/tools/test_connectors_display.py 4 passed in 3.39s
- rc 0 tests/tools/test_connector_session_scope.py 9 passed in 7.41s
- rc 0 tests/tools/test_connectors_guest_on_first_use.py 3 passed in 1.90s
- rc 0 tests/tools/test_connectors_import_deadlock.py 2 passed in 6.91s
- rc 0 tests/tools/test_connectors_live.py 3 passed in 1.32s
- rc 0 tests/tools/test_connectors_managed.py 17 passed in 2.30s

### The reds above, classed. None is known to come from this lane.
- test_inline_edit_persistence: ImportError _splice_surrogates, agent/message_sanitization.py (lane 31). NOT re-run with the stand-in.
- test_read_dedup_rewrite_boundaries: neutralize_interrupt_placeholder_rows, same file (lane 31). With the stand-in: 3 passed.
- test_connector_approval_effect: ImportError provider_routing_agent_kwargs, gateway/run_config_loaders.py. With the stand-in: 137 passed.
- tests/hermes_cli/*: conftest needs kanban_db._worker_processes, _worker_identities, _recent_worker_exits (lane 21). With the stand-in: test_config_store_writes 36 passed, test_config_save_integrity 23 passed. The other hermes_cli files are NOT re-run.
- test_config_set_preserves_comments: with the stand-in 5 passed, 4 failed on the scaffold's hermes_cli/config.py; with lane 03's wip config files copied in as well, 9 passed. So BLOCKED-BY lane 03, and lane 03's `from utils.files import roundtrip_yaml_render` works with this lane's utils/files.py.
- test_workspace_escape: the test starts a real gateway, which cannot start on the scaffold (provider_routing_agent_kwargs). 26 errors, also with the stand-in (it does not reach the child process). Not graded.
- test_async_delegation_kanban_runtime: 1 collection error, log not read. It is on lane 49's follow-up above.
- For about a minute, lane 03's wip config files were in the tree while this list ran. The connector rows near that point ran against either version.

## Left
1. Run the rest of the list (run.txt, attached): everything after the last line of the table above.
2. Re-run with the stand-in (t2.sh + lane_standins.py, attached): test_inline_edit_persistence and the red hermes_cli files not named above.
3. Write lane-15.md and lane-15.json, drop this file, push parity/s3/lane-15 (one commit on 3307790714c3 with the card id).
Set-up: stage the merge, copy this branch's files in, run the brief's scaffold.sh 15, apply the lane 50 line to tools/file_operations_lint_shell.py, uv sync. About 2 minutes on msa2-2, where uv 0.13.5 is under ~/.hermes-worker/tools. The helper scripts hold this run's workspace path: change it.
