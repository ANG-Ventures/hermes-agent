# Lane 15 (files), parity slice 3, card t_a548ce31

Base 3307790714c3, upstream 8868ca718caa. Conflict fingerprint cfc9b604 reproduced on each run. All 16 files are resolved: 8 kept, 8 deleted. The commit does not build alone. The assembler applies what lane-15.json lists.

## Files

- tools/builtin/files/search.py: upstream's Searcher, plus the fork's heavy-root refusal, the `rg: ` tag on rg's stderr in both transports, and the PCRE2 detector with one retry. Upstream's `row_mark` is kept. Risk: the shell transport now swaps file descriptors around upstream's `_mark_rows`; tested on Linux only.
- tools/builtin/files/operations.py: upstream, plus the fork's read-back after a write that no sha256 verified, the error for a V4A patch with no file header, and the empty patch as a no-op. Upstream's precheck of denied targets is kept. Risk: a backend that has no sha256sum and answers `cat` with nothing gets a write error (see test_hosted_relative_paths below).
- tools/builtin/files/tool.py: upstream, plus the refusal of write_file and patch after a sibling's write (t_f4377203), judged on upstream's `current_version`, and the pkill script guard. The refusal carries upstream's key `stale_write_blocked` and the fork's `sibling_write_blocked`. Risk: none known.
- tools/AGENTS.md: upstream's paths, plus the fork's stop rule (R3-5), detached units and admission. Risk: text only.
- tools/connectors/catalog_tool.py, tools/connectors/tool.py, tools/session_search_tool.py: upstream's code and schemas with brand-neutral wording (fork #1682). Risk: none known.
- utils/files.py: upstream, with the merge step split into `_roundtrip_merge_state` so that the fork's `roundtrip_yaml_render` and upstream's `atomic_roundtrip_yaml_save` share it. Risk: none known.
- DELETED tools/file_state.py: moved to tools/builtin/files/state.py (below).
- DELETED tools/file_operations_common.py: `LintResult.warnings` moved to tools/builtin/files/models.py.
- DELETED tests/tools/test_file_operations.py, test_file_tools.py, test_search_error_guard.py, test_file_state_registry.py, test_file_tools_live.py, test_known_file_write_baseline.py: upstream removed them (#167525). The fork's cases are in tests/tools/builtin/files/test_fork_file_tools.py.

## Extra edits

- tools/builtin/files/state.py: the fork's cross-process layer (flock, published last writer, `sibling_write_conflict`) around upstream's FileLedger. Hosted (sandbox) scopes stay local to the process. 18 of the 19 fork names are here. The other, `FileStateRegistry._sibling_conflict`, is now `FileLedger.decide()` returning `Refusal.SIBLING_WROTE`, read by `sibling_write_conflict()`.
- tools/builtin/files/models.py: `LintResult.warnings` and the `warning` status.
- tools/builtin/files/lint.py (no owner): it merged clean but called `self._exec` and `_escape_shell_arg`, which upstream's Linter does not have, so linting raised AttributeError. The fork's shell tier now uses `self.shell`.
- utils/__init__.py (no owner): exports `roundtrip_yaml_render`, which hermes_cli/config.py imports from `utils`.
- tests/tools/builtin/files/test_fork_file_tools.py: new, see above.
- tests/tools/test_hosted_relative_paths.py (no owner, new upstream test): one test's recording sandbox answers every command with nothing, so the fork's read-back reported a lost write. The test now answers `cat` with the written text. Product code is unchanged.
- tests/tools/test_pkill_argorder_guard.py, test_search_files_heavy_roots.py, test_search_files_pcre2_lookaround.py, test_file_operations_lint_shell.py: imports repointed to the new modules.

## Moved functions

- LintResult.to_dict: tools/builtin/files/models.py, same name.
- LintMixin._check_lint: tools/builtin/files/lint.py, `Linter.check`; the shell tier is `Linter._shell_lint`.
- SearchMixin._run_rg_native, _run_rg_bounded, _search_files, _run_search_pipeline, _search_with_rg: tools/builtin/files/search.py, `Searcher`, same names.
- FileStateRegistry.lock_path: tools/builtin/files/state.py, `FileLedger.lock`; the module function `lock_path` remains.
- FileStateRegistry.note_write, check_stale, forget_task: `FileLedger`, same names. `FileStateRegistry` remains as an alias of `FileLedger`.

## Registry features

None are listed for this lane.

## Fork behaviour and the test that fails without it

I switched each of these off in the staged tree and ran the named test file. All went red.

- Refusal after a sibling's write: test_fork_file_tools.py, test_sibling_agent_write_is_refused_through_handler and test_sibling_agent_write_refuses_patch (6 failed)
- A writer in another process counts as a sibling: test_fork_file_tools.py, test_write_in_another_live_process_is_refused_until_it_exits (2 failed)
- Read-back after a write: test_fork_file_tools.py, test_write_file_fails_when_content_clobbered, test_write_file_fails_when_verify_read_errors
- V4A patch with no header is an error: test_fork_file_tools.py, test_bare_unified_diff_errors_not_silent_success
- Empty V4A patch is a no-op: test_fork_file_tools.py, test_whitespace_only_patch_is_noop_without_error
- `rg: ` tag on stderr: test_fork_file_tools.py, test_old_rg_bare_os_error_never_becomes_a_match (5 failed in the file)
- PCRE2 detector: test_search_files_pcre2_lookaround.py, test_lookaround_patterns_are_detected (7 failed in the file)
- PCRE2 retry: test_fork_file_tools.py, test_pcre2_only_syntax_searches_instead_of_erroring (4 failed)
- Heavy-root refusal: test_search_files_heavy_roots.py, test_heavy_root_refused_without_a_walk (8 failed in the file)
- Shell lint tier: test_file_operations_lint_shell.py (18 failed)
- LintResult.warnings: test_file_operations_lint_shell.py (9 failed)
- pkill script guard on write_file: test_fork_file_tools.py, test_script_with_an_option_after_the_pkill_pattern_is_not_written. New in this lane: nothing failed without the guard before.

Not switched off, the guard is named from reading:

- Brand-neutral schemas: tests/tools/test_tool_description_brand_leak.py. It is red now because of other lanes' tools.
- `roundtrip_yaml_render`: tests/hermes_cli/test_config_set_preserves_comments.py.
- Lock directories, lock order and coordination after a knob flip in state.py: tests/tools/test_async_delegation_kanban_runtime.py and test_delegate_detached_safety.py. Neither ran here.

NO-GUARD: tools/AGENTS.md (text). The stop rule it describes is code in other lanes.

## Follow-ups

- FOLLOWUP: tools/file_operations_lint_shell.py (lane 50), line 19: replace `from tools.file_operations_common import LintResult` with `from tools.builtin.files.models import LintResult`. Keep the module name, lint.py imports it. All test results below have this line applied locally.
- FOLLOWUP: agent/subagents/background.py (lane 06): keep `cross_process_active_count`. state.py swallows its absence, and cross-process locking would then be off without an error. It is in parity/s3/lane-06-wip; check the final branch.
- Already done, read on the final branches: lane 37 (4f99325d76e9) keeps `pkill_argorder_block` and the `blocked_by` argument. Lane 49 (2f3eae6893f2) repointed all its `file_state` imports and keeps `_get_detached_background` and `_get_background_runtime`.

OPERATOR-DECISION: none.

## Checks

- Conflict markers, all four tokens at line start, in the 18 files: 0 hits
- Python compiles: 17 of 17 files. No duplicate function, class or test name in one scope.
- Data files: lane-15.json parses; the lane has no other.
- Names against both sides (functions, classes, methods, module variables): 0 files miss an upstream name; fork-added names not present: ['_sibling_conflict']   (explained under state.py)

## Tests

137 test files name this lane's modules. Each ran alone through the test gate with a sandboxed HOME on the staged tree, other lanes' files on upstream's side. 63 ran in run 2 (msa2-2) and 74 in run 3 (ace-media). 113 are green, 24 are not. I know of no red that comes from this lane. Three files that cover this lane's code could not be graded here, so the repair wave should run them first: test_workspace_escape, test_async_delegation_kanban_runtime and test_delegate_detached_safety.

After run 2 only two files of this lane changed: test_fork_file_tools.py and test_hosted_relative_paths.py. Both were run again.

test_old_rg_exit2_keeps_status_and_tags_stderr was already red on base 3307790714c3, where a permission-only failure is a warning. The port asserts that behaviour and adds an `os error 5` case.

### Not green

"With a local stand-in" means the missing name of the other lane was added for that run only.

- tests/agent/test_inline_edit_persistence.py: rc 1, 10 failed, 1 passed in 13.06s. BLOCKED-BY lane 31: agent/message_sanitization.py lacks _splice_surrogates
- tests/agent/test_read_dedup_rewrite_boundaries.py: rc 1, 3 failed in 4.71s. BLOCKED-BY lane 31: neutralize_interrupt_placeholder_rows; with a local stand-in 3 passed
- tests/e2e/core/security/test_workspace_escape.py: rc 4, no count. not graded: starts a real gateway, which cannot start here (provider_routing_agent_kwargs missing in gateway/run_config_loaders.py); 26 errors
- tests/hermes_cli/test_atomic_json_write.py: rc 1, 2 errors in 0.43s. BLOCKED-BY lane 21: conftest needs kanban_db._worker_processes, _worker_identities, _recent_worker_exits
- tests/hermes_cli/test_atomic_yaml_write.py: rc 1, 2 errors in 0.44s. BLOCKED-BY lane 21: conftest needs kanban_db._worker_processes, _worker_identities, _recent_worker_exits
- tests/hermes_cli/test_cli_save_config_value.py: rc 1, 3 errors in 0.45s. BLOCKED-BY lane 21: conftest needs kanban_db._worker_processes, _worker_identities, _recent_worker_exits
- tests/hermes_cli/test_config.py: rc 1, 4 skipped, 151 errors in 2.57s. BLOCKED-BY lane 21: conftest needs kanban_db._worker_processes, _worker_identities, _recent_worker_exits
- tests/hermes_cli/test_config_backend.py: rc 1, 42 errors in 0.95s. BLOCKED-BY lane 21: conftest needs kanban_db._worker_processes, _worker_identities, _recent_worker_exits
- tests/hermes_cli/test_config_dotted_key_names.py: rc 1, 14 errors in 0.64s. BLOCKED-BY lane 21: conftest needs kanban_db._worker_processes, _worker_identities, _recent_worker_exits
- tests/hermes_cli/test_config_same_tick_rewrite.py: rc 1, 3 errors in 0.47s. BLOCKED-BY lane 21: conftest needs kanban_db._worker_processes, _worker_identities, _recent_worker_exits
- tests/hermes_cli/test_config_save_integrity.py: rc 1, 23 errors in 0.88s. BLOCKED-BY lane 21: conftest needs kanban_db._worker_processes, _worker_identities, _recent_worker_exits; with a local stand-in 23 passed
- tests/hermes_cli/test_config_set_preserves_comments.py: rc 1, 9 errors in 0.62s. BLOCKED-BY lane 21: conftest needs kanban_db._worker_processes, _worker_identities, _recent_worker_exits; and lane 03: with the stand-in and lane 03's wip config files 9 passed
- tests/hermes_cli/test_config_store_writes.py: rc 1, 36 errors in 0.97s. BLOCKED-BY lane 21: conftest needs kanban_db._worker_processes, _worker_identities, _recent_worker_exits; with a local stand-in 36 passed
- tests/hermes_cli/test_connectors_cmd.py: rc 1, 6 errors in 0.61s. BLOCKED-BY lane 21: conftest needs kanban_db._worker_processes, _worker_identities, _recent_worker_exits
- tests/hermes_cli/test_file_cache_same_tick_rewrite.py: rc 1, 7 errors in 0.54s. BLOCKED-BY lane 21: conftest needs kanban_db._worker_processes, _worker_identities, _recent_worker_exits
- tests/hermes_cli/test_web_server_files.py: rc 1, 2 skipped, 57 errors in 2.75s. BLOCKED-BY lane 21: conftest needs kanban_db._worker_processes, _worker_identities, _recent_worker_exits
- tests/tools/test_async_delegation_kanban_runtime.py: rc 2, 1 error in 0.22s. BLOCKED-BY lane 49: imports tools.async_delegation, which moved. Lane 49 repointed the file on its final branch
- tests/tools/test_connector_approval_effect.py: rc 1, 6 failed, 131 passed in 17.54s. another lane: gateway/run_config_loaders.py lacks provider_routing_agent_kwargs; with a local stand-in 137 passed
- tests/tools/test_connectors_mcp_wave3_e2e.py: rc 1, 2 failed, 26 passed in 39.27s. BLOCKED-BY lane 31: agent/message_sanitization.py lacks _splice_surrogates (both failures follow it in the log)
- tests/tools/test_delegate_detached_safety.py: rc 2, 1 error in 0.18s. BLOCKED-BY lane 49: imports tools.async_delegation, which moved. Lane 49 repointed the file on its final branch
- tests/tools/test_execute_code_deleted_cwd.py: rc 1, 2 failed in 3.31s. another lane: gateway/session_context.py lacks bridge_session_env
- tests/tools/test_hosted_deny_by_default.py: rc 1, 3 failed, 23 passed in 4.71s. BLOCKED-BY lane 31: agent/message_sanitization.py lacks _splice_surrogates
- tests/tools/test_sandbox_scope_conformance.py: rc 1, 1 failed, 30 passed in 4.87s. another lane: gateway/run_config_loaders.py lacks provider_routing_agent_kwargs
- tests/tools/test_tool_description_brand_leak.py: rc 1, 3 failed, 2 passed in 3.94s. other lanes: 59 brand tokens, none in a tool this lane owns (names in the message: browser, execute_code, cronjob, kanban and others); stale import `toolsets`; stale exclusions x_search, xai_video_edit, xai_video_extend

### Green

- tests/agent/lsp/test_backend_gate.py: 2 passed in 0.47s
- tests/agent/lsp/test_custom_servers.py: 2 passed, 1 warning in 0.55s
- tests/agent/lsp/test_diagnostics_field.py: 3 passed in 0.67s
- tests/agent/lsp/test_install_and_lint_fixes.py: 4 passed in 0.49s
- tests/agent/lsp/test_late_verdict_freshness.py: 1 passed in 0.48s
- tests/agent/lsp/test_shell_linter_lsp_skip.py: 6 passed in 0.95s
- tests/agent/test_file_safety_case_insensitive.py: 3 passed, 4 skipped in 0.42s
- tests/agent/test_file_safety_container_mirror.py: 4 passed in 0.53s
- tests/agent/test_file_safety_credentials.py: 20 passed in 1.18s
- tests/agent/test_file_safety_session_state.py: 3 passed in 0.55s
- tests/agent/test_file_safety_sibling_profiles.py: 3 passed in 0.98s
- tests/agent/test_inline_session_search_profile.py: 1 passed in 0.64s
- tests/agent/test_proactive_prune_archive.py: 10 passed in 2.00s
- tests/agent/test_proactive_prune_archive_durability.py: 2 passed in 13.20s
- tests/agent/test_verification_evidence.py: 79 passed in 1.23s
- tests/test_atomic_json_writers_unified.py: 6 passed in 0.39s
- tests/tools/builtin/files/test_cwd.py: 8 passed, 1 skipped in 3.45s
- tests/tools/builtin/files/test_device_search.py: 5 passed in 0.82s
- tests/tools/builtin/files/test_extract.py: 9 passed in 2.40s
- tests/tools/builtin/files/test_fork_file_tools.py: 36 passed (run 3, after the pkill case was added)
- tests/tools/builtin/files/test_guards.py: 11 passed in 11.18s
- tests/tools/builtin/files/test_lint.py: 9 passed, 1 skipped in 5.46s
- tests/tools/builtin/files/test_patch.py: 67 passed in 88.30s (0:01:28)
- tests/tools/builtin/files/test_read.py: 17 passed in 28.27s
- tests/tools/builtin/files/test_search.py: 30 passed, 3 skipped in 15.95s
- tests/tools/builtin/files/test_staleness.py: 14 passed in 5.22s
- tests/tools/test_accretion_caps.py: 3 passed in 0.98s
- tests/tools/test_approval_sensitive_home_writes.py: 146 passed in 2.65s
- tests/tools/test_arg_coercion_union.py: 14 passed in 2.11s
- tests/tools/test_arg_validation.py: 11 passed in 3.70s
- tests/tools/test_code_execution_file_rpc.py: 1 passed in 2.58s
- tests/tools/test_config_write_identity_backends.py: 2 passed in 0.72s
- tests/tools/test_connector_accounts.py: 13 passed in 1.54s
- tests/tools/test_connector_dispatch_policy.py: 5 passed in 2.22s
- tests/tools/test_connector_effect_evidence.py: 7 passed in 1.02s
- tests/tools/test_connector_execute_account_guard.py: 183 passed in 7.17s
- tests/tools/test_connector_local_batches.py: 5 passed in 2.84s
- tests/tools/test_connector_session_scope.py: 9 passed in 7.41s
- tests/tools/test_connector_staged_files_account.py: 30 passed in 6.41s
- tests/tools/test_connector_wire_identity.py: 14 passed in 1.24s
- tests/tools/test_connectors_catalog.py: 15 passed in 2.95s
- tests/tools/test_connectors_contract.py: 3 passed in 1.19s
- tests/tools/test_connectors_display.py: 4 passed in 3.39s
- tests/tools/test_connectors_guest_on_first_use.py: 3 passed in 1.90s
- tests/tools/test_connectors_import_deadlock.py: 2 passed in 6.91s
- tests/tools/test_connectors_live.py: 3 passed in 1.32s
- tests/tools/test_connectors_managed.py: 17 passed in 2.30s
- tests/tools/test_connectors_mcp.py: 17 passed in 14.40s
- tests/tools/test_connectors_mcp_authorize_no_token.py: 4 passed in 7.63s
- tests/tools/test_connectors_mcp_launch.py: 110 passed in 2.22s
- tests/tools/test_connectors_mcp_wave1.py: 3 passed in 4.58s
- tests/tools/test_connectors_operation.py: 7 passed in 1.10s
- tests/tools/test_connectors_tool.py: 20 passed in 5.34s
- tests/tools/test_cross_profile_guard.py: 5 passed in 2.43s
- tests/tools/test_env_cache_backend_match.py: 8 passed in 1.77s
- tests/tools/test_escape_drift_autocorrect.py: 26 passed in 5.99s
- tests/tools/test_file_operations_delete.py: 10 passed in 5.34s
- tests/tools/test_file_operations_lint_shell.py: 20 passed, 1 skipped in 7.17s
- tests/tools/test_file_ops_dead_cwd.py: 7 passed in 9.57s
- tests/tools/test_file_ops_single_roundtrip.py: 63 passed in 27.79s
- tests/tools/test_file_tools_confined_backend.py: 3 passed in 3.76s
- tests/tools/test_fuzzy_match.py: 78 passed in 2.17s
- tests/tools/test_fuzzy_match_gutter.py: 15 passed in 1.14s
- tests/tools/test_gateway_cwd_contract.py: 2 passed in 1.00s
- tests/tools/test_hosted_host_disclosure.py: 8 passed in 2.53s
- tests/tools/test_hosted_relative_paths.py: 15 passed after the test edit; before it 1 failed, 14 passed
- tests/tools/test_hosted_tilde_paths.py: 18 passed in 3.22s
- tests/tools/test_hosted_tool_refusals.py: 13 passed in 1.53s
- tests/tools/test_macos_protected_search.py: 3 passed, 5 skipped in 0.92s
- tests/tools/test_patch_multimatch_locations.py: 3 passed in 0.90s
- tests/tools/test_patch_parser_path_aliases.py: 10 passed in 6.11s
- tests/tools/test_patch_ws_diagnosis.py: 4 passed in 0.85s
- tests/tools/test_pkill_argorder_guard.py: 17 passed, 1 skipped with lane 37's final tools/terminal_tool_guards.py; without it ImportError pkill_argorder_block
- tests/tools/test_protected_instruction_cli_channel.py: 5 passed in 1.07s
- tests/tools/test_read_special_file_guard.py: 9 passed in 1.48s
- tests/tools/test_search_dead_session_cwd.py: 2 passed in 5.68s
- tests/tools/test_search_filename_hidden_dirs.py: 1 passed in 3.23s
- tests/tools/test_search_files_cpu_windows.py: 12 passed, 1 skipped in 1.01s
- tests/tools/test_search_files_heavy_roots.py: 17 passed in 1.82s
- tests/tools/test_search_files_pcre2_lookaround.py: 23 passed in 1.18s
- tests/tools/test_search_files_schema_platform.py: 1 passed, 1 skipped in 1.11s
- tests/tools/test_search_grep_pruned_permissions.py: 10 passed in 3.95s
- tests/tools/test_search_multi_root_warnings.py: 6 passed in 2.91s
- tests/tools/test_search_native_rg.py: 5 passed in 9.05s
- tests/tools/test_search_native_rg_exited_leader.py: 2 skipped in 0.08s
- tests/tools/test_search_pattern_arguments.py: 114 passed in 59.65s
- tests/tools/test_search_unreadable_bound.py: 5 passed in 3.30s
- tests/tools/test_session_cwd_store.py: 10 passed in 2.31s
- tests/tools/test_session_search.py: 96 passed in 17.40s
- tests/tools/test_session_search_data_use.py: 4 passed in 1.93s
- tests/tools/test_session_search_profile_scope.py: 5 passed in 2.31s
- tests/tools/test_session_search_read_counts.py: 6 passed in 2.78s
- tests/tools/test_session_search_readonly.py: 2 passed in 1.42s
- tests/tools/test_session_search_redaction.py: 21 passed in 4.30s
- tests/tools/test_session_search_sender_scope.py: 11 passed in 2.87s
- tests/tools/test_session_search_worker_store.py: 2 passed in 1.34s
- tests/tools/test_skill_lock.py: 51 passed in 2.89s
- tests/tools/test_tool_output_limits.py: 12 passed in 1.04s
- tests/tools/test_windows_agent_loop_papercuts.py: 12 passed, 6 skipped in 2.07s
- tests/tui_gateway/test_connector_account_surface.py: 1 passed in 0.93s
- tests/tui_gateway/test_connector_accounts_rpc.py: 4 passed in 2.67s
- tests/tui_gateway/test_connector_operation_e2e.py: 2 passed in 7.32s
- tests/tui_gateway/test_connector_operation_rpc.py: 9 passed in 5.88s
- tests/tui_gateway/test_connectors_page_identity.py: 7 passed in 2.03s
- tests/utils/test_atomic_replace_symlinks.py: 16 passed, 12 skipped in 0.41s
- tests/utils/test_atomic_write_fsync_dir_target.py: 2 passed in 0.40s
- tests/utils/test_atomic_write_text_metadata.py: 10 passed in 0.33s
- tests/utils/test_roundtrip_yaml_comment_properties.py: 301 passed in 4.29s
- tests/utils/test_roundtrip_yaml_next_section_comments.py: 50 passed in 2.89s
- tests/utils/test_utils_atomic_roundtrip_yaml_save.py: 24 passed in 0.55s
- tests/utils/test_utils_atomic_writers_deleted_profile.py: 7 passed in 0.42s
- tests/utils/test_utils_rmtree_readonly.py: 2 passed, 1 skipped in 0.37s
- tests/utils/test_yaml_indent_consistency.py: 2 passed in 0.39s
