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
