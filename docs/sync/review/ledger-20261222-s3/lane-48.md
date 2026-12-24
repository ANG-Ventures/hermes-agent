# Lane 48 (mcp-hooks), card t_299b162b

ours 3307790714c3, theirs 8868ca718caa, fingerprint cfc9b604f4d8 matched. 7 files resolved, 16 deleted, 25 extra edits. The commit is not buildable alone.

## Files: hooks
- agent/shell_hooks.py: deleted, upstream made it a package. The fork change is in agent/shell_hooks/ (next lines). Fork `_spawn_once` is now a closure in runner.py `_spawn` over upstream's `spawn_hook`; `_is_json_object` is dropped, no caller left.
- agent/shell_hooks/spec.py: missing_hook_policy and batch_python_hooks parsed onto every spec.
- agent/shell_hooks/wire.py: session_cwd, session_git_env and session_git_config_env in the terminal pre_tool_call payload.
- agent/shell_hooks/spawn.py: redacted `error` for the model, full `error_detail` for the operator, `infra_failure` for an absent hook.
- agent/shell_hooks/runner.py: self-heal and missing-hook policy, crash is not reported as a deny, hook_display_name, batching.
- agent/shell_hooks/registry.py: reset_for_tests also clears the missing-hook pages.
- agent/shell_hooks/rewake.py: the log line uses error_detail, because `error` is now redacted.
- agent/shell_hooks_batch.py, agent/shell_hooks_missing.py: imports follow the package. Hooks with upstream's new async_rewake are kept out of the batch, or they would run twice.
- agent/transports/hermes_tools_mcp_server.py: both sides: upstream's tools.schemas/tools.calls imports, the fork's route-note relabel.
Residual risk: wire.py depends on lane 37 names (FOLLOWUP).

## Files: MCP
- tools/mcp_tool.py, mcp_tool_config.py, mcp_tool_handlers.py, mcp_tool_health.py, mcp_tool_transport.py: deleted, moved to tools/mcp/. hermes_agent/compat/moves.py already maps mcp_tool, _config and _handlers.
- tools/mcp_tool_agent.py: upstream's generated shim as is; the fork change is in agent/tool_snapshot.py (wrapped provider schemas are normalised, so lcm_* tools survive a refresh).
- tools/mcp/errors.py, handlers.py, policy.py: a write refused by HTTP 404 plus a session-refusal reply is resent once. The fork's per-server record is replaced by upstream's per-call status ledger `_TOOL_CALL_STATUSES`: same rule, keyed by JSON-RPC id. The breaker treats a missing open time as long ago.
- tools/mcp/connection.py, models.py: in-flight HTTP session probe (`_watch_http_session`); its ping does not write into the call's own ledger.
- tools/mcp/transport.py: child env carries only HERMES_KANBAN_DB; the live endpoint token is registered as a per-server credential.
Residual risk: the 404 rule was rewritten on a new mechanism, so read handlers.py `_resend_session_rejected_write` first in review.

## Files: tests
- tests/agent/test_shell_hooks.py (3 hunks), test_shell_hooks_batch.py, _fail_closed.py, _missing.py, test_shell_hook_dispatcher_cache.py, tests/hermes_cli/test_plugins.py, tests/tui_gateway/test_profile_shell_hooks.py: fork cases kept, patched names point at the package modules. Two upstream cases are replaced by the fork's opposite rulings: test_empty_stdout_passes_fail_closed -> test_empty_stdout_blocks_fail_closed; test_fail_closed_missing_command_blocks -> test_fail_closed_missing_command_is_infra_failure.
- tests/hermes_cli/test_pre_command_hook.py: upstream's newer signature, fork comment kept.
- tests/tools/mcp/test_mcp_fork_contracts.py: NEW, holds the fork cases of the deleted MCP test files.
- tests/tools/test_mcp_tool_session_expired.py: deleted. The 404 cases are in the new file, condensed. test_session_rejection_recorder has no subject (that recorder is gone).
- tests/tools/test_mcp_liveness.py, test_mcp_tool.py, test_mcp_stdio_init_timeout.py, test_mcp_tool_issue_948.py: deleted. Replacements in the new file: test_live_endpoint_token_is_a_long_lived_credential, test_shutdown_is_parallel, test_hanging_stdio_handshake_unwinds_by_itself, test_hung_malware_check_fails_open.
- tests/tools/test_mcp_stability.py: deleted. Its fork case (a source-text check) is now test_hung_reload_does_not_block_the_config_watcher in test_cli_mcp_config_watch.py.
- tests/tools/test_mcp_cancelled_error_propagation.py, test_mcp_image_content.py, test_mcp_oauth_metadata.py, test_mcp_utility_capability_gating.py: deleted as upstream did; no function added or changed by the fork.
- tests/hermes_cli/test_cli_mcp_config_watch.py: kept against upstream's deletion (its subject still exists), on config_version_or_none and `/reload mcp`.
- tests/hermes_cli/test_mcp_startup.py: kept with the two fork cases only, on the new module paths.
- tests/tools/test_mcp_http_inflight_session_loss.py, tests/run_agent/test_run_agent_tool_exec.py, tests/tools/test_delegate_sibling_shell_isolation.py: imports moved to the new modules. The first also gained test_probe_status_never_lands_in_the_calls_own_ledger.

- tests/agent/test_refresh_agent_mcp_tools.py: merged clean but patched model_tools.get_tool_definitions; two tests now patch tools.schemas.

## Registry features
The lane lists none. The registry row that names agent/shell_hooks_batch.py (warm dispatcher) survives; its test file passes with lane 03's wip files.

## Fork behaviour and its guard
- 404 resend: test_write_refused_by_404_is_resent_once, test_write_without_proof_of_refusal_is_sent_once, test_late_404_of_an_earlier_call_does_not_license_a_resend, test_each_call_is_judged_by_its_own_404
- In-flight session probe: tests/tools/test_mcp_http_inflight_session_loss.py
- Breaker without an open time: test_breaker_without_an_open_time_is_not_open
- Board DB pin only: test_stdio_child_gets_the_board_db_pin_but_no_board_pointer
- Missing-hook policy, batching, fail-closed wording: tests/agent/test_shell_hooks_missing.py, _batch.py, _fail_closed.py, test_shell_hooks.py
- Session cwd in the hook payload: test_terminal_pre_tool_call_carries_recorded_session_cwd
- Wrapped provider schemas survive a refresh: test_refresh_preserves_wrapped_context_engine_schemas and test_refresh_preserves_wrapped_memory_provider_schemas. Both fail with upstream's agent/tool_snapshot.py.
Apart from that last pair, these tests were not re-run with the behaviour removed.

NO-GUARD: agent/tool_snapshot.py wrapped-schema normalisation: I did not look for or run a test for it.
NO-GUARD: agent/shell_hooks_batch.py leaves async_rewake hooks out of the batch.
NO-GUARD: agent/shell_hooks/rewake.py logs error_detail.
NO-GUARD: the 404 recorder being attached to the owned HTTP client (fork test_owned_streamable_client_records_a_404_for_its_own_server patched a seam that is gone; not ported).

FOLLOWUP: terminal_backends/environment_session_env.py (lane 37) needs SESSION_GIT_CONFIG_COVERAGE (fork: tools/environments/base_session_env.py); agent/shell_hooks/wire.py::_terminal_session_git_config_env imports it from there
FOLLOWUP: tools/terminal_tool.py (lane 37) must keep these names importable: call_shell_scope, current_env_git_id, get_session_git_env, get_session_git_cfg, release_delegate_shell_scope, get_session_cwd; agent/shell_hooks/wire.py reads them through sys.modules['tools.terminal_tool'] and silently omits session_cwd/session_git_env when that module is gone
FOLLOWUP: terminal_backends/environment.py (lane 37) needs shell_scope (fork: tools/environments/base.py); tests/tools/test_delegate_sibling_shell_isolation.py imports it from there
FOLLOWUP: agent/redact.py (lane 13) must export register_credential_redaction_value; tools/mcp/transport.py::_live_endpoint imports it from agent.redact, and without it every HTTP MCP connect fails
FOLLOWUP: hermes_cli/plugins.py and hermes_cli/plugins_dispatch.py (lane 03) must keep _callback_label, HookInvocation and current_hook_invocation (present in its wip branch); agent/shell_hooks_batch.py imports the last one
FOLLOWUP: hermes_cli/plugins_dispatch.py (lane 03) comment names agent/shell_hooks.py; the path is now agent/shell_hooks/
FOLLOWUP: agent/subagents/spawn.py (lane 49) must keep _release_child_handles and child._delegate_shell_key (present in its wip branch); tests/tools/test_delegate_sibling_shell_isolation.py imports it from there

OPERATOR-DECISION: none.

## Checks
- Conflict markers (all four tokens) in the resolved and extra files: 0
- Python compile of those files: ok. No data files in this lane.
- Function names: every fork-added name of the seven old modules exists in the new ones except `_spawn_once` (above). Upstream names lost: `_is_json_object` (above), the two test cases above, and TestThreadToolWhitelist.test_whitelist_is_thread_local in tests/hermes_cli/test_plugins.py, which the staged merge had already dropped.
- Duplicate function, class or test names in a file: 0
- No other lane's pushed branch touches a file listed here (checked against the branches on the fork; lane 37 had none yet).

## Tests
Run on msa2-1, one file per process, sandboxed HOME, through test-gate, other lanes' files filled with upstream's side. A one-line stand-in for register_credential_redaction_value was added to agent/redact.py for the runs from the third batch on (not committed).

| file | result |
|---|---|
| tests/tools/mcp/test_mcp_fork_contracts.py | 20 passed |
| tests/tools/test_mcp_http_inflight_session_loss.py | 6 passed |
| tests/tools/mcp/test_mcp_http_lifecycle.py | 17 passed |
| tests/tools/mcp/test_mcp_call_rejection_wiring.py | 2 passed |
| tests/tools/mcp/test_mcp_http_reconnect_races.py | 6 passed |
| tests/tools/mcp/test_mcp_input_required.py | 8 passed |
| tests/tools/mcp/test_mcp_stdio_lifecycle.py | 14 passed |
| tests/tools/mcp/test_mcp_trust_and_capabilities.py | 7 passed |
| tests/tools/mcp/test_mcp_keepalive_probe.py | 15 passed |
| tests/tools/mcp/test_mcp_pure_contracts.py | 13 passed |
| tests/agent/test_shell_hooks.py | 87 passed, 2 skipped |
| tests/agent/test_shell_hooks_missing.py | 36 passed |
| tests/agent/test_shell_hooks_fail_closed.py | 62 passed |
| tests/agent/test_shell_hooks_consent.py | 14 passed |
| tests/agent/test_shell_hooks_tree_kill.py | 6 passed |
| tests/agent/test_shell_hooks_batch.py | 4 failed, 12 passed; with lane 03's wip plugins files 16 passed |
| tests/agent/test_shell_hook_dispatcher_cache.py | 6 failed, 42 passed; with lane 03's wip plugins files 48 passed |
| tests/agent/test_refresh_agent_mcp_tools.py | 26 passed |
| tests/agent/test_compaction_tool_refresh.py | 3 passed |
| tests/agent/transports/test_hermes_tools_mcp_server.py | 12 passed |
| tests/agent/test_safe_worker_policy.py | 21 passed |
| tests/agent/test_outbound_webhooks.py | 34 passed |
| tests/tui_gateway/test_profile_shell_hooks.py | 3 passed |
| tests/agent/test_shell_hooks_rewake.py | 8 failed, 38 passed: BLOCKED-BY lane 32 (gateway/run_config_loaders.py provider_routing_agent_kwargs) |
| tests/tools/test_delegate_sibling_shell_isolation.py | 40 failed, 16 passed: BLOCKED-BY lanes 37 and 49 (shell_scope and the per-child shell functions are on upstream's side); the 40 were not classed one by one |
| tests/tools/test_hosted_host_effects.py | 3 failed, 11 passed: agent.message_sanitization._splice_surrogates missing, another lane's file |
| tests/tools/test_kanban_descendant_scope.py | 1 failed, 3 errors: fixture kanban_pins missing (conftest), 1 StopIteration not looked into |
| tests/hermes_cli/test_plugins.py, test_pre_command_hook.py, test_mcp_startup.py, test_cli_mcp_config_watch.py, test_hooks_cli.py, test_marked_home_host_commands.py | not run: fixtures need hermes_cli.kanban_db._worker_processes, another lane's file |
| tests/run_agent/test_run_agent_tool_exec.py | not run: tests/agent/conftest.py has no _block_real_claude_keychain yet |
| tests/gateway/test_shell_hook_resync.py | not run: tests/conftest.py has no TEST_PLACEMENT_ROOT_RECEIPT yet |
| tests/gateway/test_hook_consent_resync.py | not run: BLOCKED-BY lane 32 (provider_routing_agent_kwargs) |
