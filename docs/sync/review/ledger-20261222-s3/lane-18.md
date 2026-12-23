# Lane 18 (aux-client), card t_bf9d9b20

14 files / 52 hunks resolved, 15 extra edits. Fingerprint of the staged merge matched (cfc9b604...). The commit is not buildable alone.

## Files

| File | Choice and why | Residual risk |
|---|---|---|
| agent/auxiliary_client.py | Upstream's structure: every retry, refresh and fallback decision reads `classify_api_error` through agent/auxiliary_error_policy.py (49165bcaff4). Fork behaviour put back on it, listed below | largest file of the lane |
| agent/client_lifecycle.py | Both. `credential_refresh_lock` returns the fork's `route_lock`, because two locks taken in either order would deadlock. `_swap_credential` keeps the fork's tri-state SwapOutcome | direct-fork credential pin (t_c503c92a): NO-GUARD below |
| agent/transports/codex.py | Upstream's form of the system-prompt move, see OPERATOR-DECISION 1. Fork guard for an `extra_body` input override kept | older models on the Codex backend |
| agent/aux_accounting.py | Both: upstream's accounting plus the fork's capture/replay, `get_accounting_context`, Blackbox turn and unknown-usage flags | flags need lane 44's signature, present on its branch |
| agent/codex_runtime.py | Both. One repair: the fork had the "no last usage" reset inside the `suppress` of `note_compaction`, so an error there skipped it. It is back at upstream's place | none known |
| agent/acp_client.py | Upstream plus the fork's refusal marker | none known |
| agent/auxiliary_health.py | Upstream plus the 60 s hold for "sub pool exhausted" | none known |
| agent/auxiliary_hooks.py | Merged; the prompt is read with upstream's `extract_developer_prompt` | none known |
| agent/bedrock_adapter.py | Merged | ultrafast tests red through hermes_cli/models.py, see tests |
| agent/codex_headers.py | Upstream; the account id still comes from the fork's one parser (`get_codex_account_id`) | none known |
| agent/codex_responses_adapter.py | Upstream; `_extract_responses_message_text` and `_native_responses_replay_items` are gone upstream | none known |
| agent/transports/chat_completions.py | Fork's capability-flag effort route kept, so the Kimi and TokenHub host branches stay out; confab notice and bridge route suffix kept | none known |
| tests/agent/test_codex_xai_oauth_recovery.py | Merged | none known |
| tests/agent/test_run_agent_codex_responses.py | Merged. Five tests upstream deleted as low value stay deleted (8868ca718ca) | 16 tests cannot run yet, see tests |

Extra edits (no lane owns them and no pushed lane branch touches them):
- agent/auxiliary_error_policy.py: "sub pool exhausted" and "context length exceeded" labels; relay deploy drain and lane-door 503 never fall back.
- agent/auxiliary_profile_gates.py: uses the shared reasoning-control table, plus Vertex's `extra_body.google.thinking_config`. Without it Vertex aux calls also got a generic `reasoning` field.
- hermes_cli/goal_judge_chain.py: classifies through the new policy instead of the removed predicates; imports `served_profile_child_env` from terminal_backends.local.
- Seven test files expected a bool from `_swap_credential`: they now expect SwapOutcome.
- test_lcm_context_window_fallback, test_auxiliary_pool_exhausted_fallback: call the new policy. The pool test loses its HTTP 400 case: the shared classifier matches the relay text whatever the status, as the fork's main lane already did.
- test_codex_no_tools_nonetype, test_codex_transport, test_codex_transport_cron_scope: follow OPERATOR-DECISION 1.

## Fork behaviour carried, and the test that covers it

The tests are green in this tree. I did not revert each behaviour to see its test fail.
- Relay deploy-drain and lane-door wait on the same route: test_aux_relay_deploy_drain.
- "sub pool exhausted" reaches the fallback chain, 60 s hold: test_auxiliary_pool_exhausted_fallback.
- Context-length rejection walks to a larger seat, no quarantine, no same-provider retry: test_lcm_context_window_fallback.
- `provider: auto` rung in a chain: test_aux_fallback_chain_auto_rung.
- Cost sink: test_aux_cost_sink_race. Response validator: test_compression_duration_log.
- Route id headers: test_route_id_correlation (2 store tests blocked). Gemini bridge claims: test_gemini_bridge_claims.
- Single-attempt mode, capture and replay of accounting, goal judge chain: test_goal_judge_fallback.
- `extra_body` input override keeps the system prompt: test_codex_backend_extra_body_input_override_keeps_system_prompt.
- Tri-state swap: test_credential_exhaustion_keyless_abort (not run by this lane), test_anthropic_credential_ownership.
- NO-GUARD: Kimi OAuth aux client; `credential_refresh_lock` being the route lock; the direct-fork credential pin; `note_compaction` failing without skipping the usage reset. I found no test that names them.

## Registry features

- Row 82, ACP refusal marker: kept in agent/acp_client.py (`_apply_acp_refusal_marker`); test_acp_refusal_marker passes.

## moved_functions

- `_is_transient_transport_error`, `_FALLBACK_REASONS`: dropped, their role is `classify_api_error` through auxiliary_error_policy (`same_provider_retry`, `fallback_label`).

## Names clean files import from these files

- `_CODEX_INSTRUCTIONS_STUB`, `responses_system_prompt`: gone, all callers updated; lane 38's branch already uses `extract_developer_prompt`.
- `get_accounting_context`, `capture_aux_accounting`, `replay_aux_accounting`, `_persistent_wait_ticker`: present.

## Decisions and follow-ups

- OPERATOR-DECISION 1 (taken): the Codex system-prompt move uses upstream's version (a41b998c310) of the fork's t_cc446f44, by doctrine D2. Differences from the fork today: a model older than gpt-6.2 on the Codex backend keeps `instructions`; gpt-6.2+ on other non-xAI Responses routes gets the developer item too; no stub is sent; with an `instructions` override both prompts go out. The fork's cache measurement was on gpt-6.2-sol, which upstream covers. To go back, restore the stub in agent/transports/codex.py.
- FOLLOWUP (lane 33): `agent/agent_init.py`, _resolve_per_model_threshold and the other callers of _compression_threshold_for_model: keep the fork's call `_cthresh_fn(agent.model, agent.provider)`; upstream's allow_codex_gpt55_autoraise argument does not exist on the resolved function (the fork gates builtins with per_model_builtins_enabled). Inside `with suppress(Exception)` the TypeError would be silent and the threshold lost.
- FOLLOWUP (lane 50): `agent/replay_cleanup.py`, module imports: add `import re` after the module docstring imports: the clean merge dropped the import, line 201 still calls re.sub (NameError on every Codex app-server turn start). No lane owns the file.
- FOLLOWUP (lane 50): `hermes_cli/kanban_headroom.py`, lines 1005 and 1062: import run_control_scope, control_socket_path, control_sockets from terminal_backends.ssh, not tools.environments.ssh (the old path raises ImportError on lane 37's tree)
- FOLLOWUP (lane 50): `hermes_cli/kanban_worker_hosts.py`, line 63: import run_control_scope from terminal_backends.ssh
- FOLLOWUP (lane 50): `hermes_cli/kanban_worker_ident_probe.py`, lines 69 and 70: import ssh and remote_common from terminal_backends, not tools.environments
- FOLLOWUP (lane 33): `tests/agent/test_primary_runtime_restore.py`, lines 600 and 623: `agent._swap_credential(...) is True` -> `is SwapOutcome.SWAPPED`, with `from run_agent import SwapOutcome` (fork's tri-state)

## Checks

- Conflict markers (all four tokens) in the 29 files: 0. Python compiles: yes. Duplicate function or test names inside a file: none.
- Imports: every name these files import exists, and every name the tree takes from the 15 product files exists (AST scan over all tracked Python files), with the other lanes' branches laid over the staged merge at about 02:05 PST.
- Function names against both sides. Missing fork-changed names: `_is_pool_exhausted_error`, `_is_context_length_error`, `_is_transient_transport_error` (now in the policy), `_next_fallback_after_context_rejection` (now `_next_fallback_after_quarantine` with `window_miss`), `_CODEX_INSTRUCTIONS_STUB`, `responses_system_prompt`. All other names missing against the fork were removed by upstream too. Missing against upstream: `base64` (codex_headers), `KIMI_K3_EFFORTS`, `KIMI_K3_OVERRIDES`, `kimi_supported_efforts`, `requested_effort`, `tokenhub_effort`, `clamp_effort` (imports of the host branches the fork removed) and the argument `allow_codex_gpt55_autoraise` (FOLLOWUP).

## Tests

Tree: staged merge plus all other lanes' pushed files (many still WIP). HOME sandboxed, HERMES_HOME unset, plain pytest in the workspace venv in groups of 16 files, not through the test gate. About 210 files that name a lane module; the other roughly 430 files that import one only in passing were not run.

Green after the fixes in this commit: all aux, bedrock, codex and chat-completions files run, except these:

| Test file | Failed | Class |
|---|---|---|
| codex_responses_adapter/test_replay_fidelity | 9 | BLOCKED-BY session store: `unknown capability attribute 'delegation_mirror'` (persistence/sqlite) |
| test_codex_app_server_integration, _persist, _redaction, _thread_resume, _cache_write, test_codex_echo_ownership, test_codex_persistent_turn | 46 | FOLLOWUP replay_cleanup `import re`, or delegation_mirror |
| transports/test_codex_app_server_persistent, test_codex_event_projector, test_codex_transport_cron_scope | 5, 1, 1 | the same two causes |
| test_compaction_events, test_compression_stall_interrupt | 3, 8 | delegation_mirror; one `log_prefix` error in agent/turn_recovery.py (lane 35); one session-id assertion not diagnosed |
| test_bedrock_anthropic_foreign_reasoning | 3 | BLOCKED-BY lane 33 (`write_user_row_content`) |
| test_run_agent_codex_responses | 16 | BLOCKED-BY lane 33 (`write_user_row_content`), one delegation_mirror |
| test_safety_refusal_display | 7 | BLOCKED-BY lane 33 (`check_toolset_requirements`, `write_user_row_content`) |
| test_bedrock_context_cache | 2 | BLOCKED-BY lane 38 (`_settle_unaccepted_billed_responses`) |
| test_bedrock_ultrafast | 9 | not this lane's file: hermes_cli/models.py (lane 20) returns no ultrafast tier for the Bedrock mantle route |
| test_compression_refusal_observability, test_compression_fence_cancels_aux_stream | 5, 1 | fail inside agent/context_compressor.py (lane 31) or the store; not diagnosed further |
| cli/test_codex_service_tier_table | 2 | BLOCKED-BY lane 33 (`_regate_service_tier_overrides`), one `log_prefix` in turn_recovery (lane 35) |
| cron/test_codex_execution_paths, gateway/test_codex_hygiene_compaction, gateway/test_hold_stream_codex_failure | 3, 2, 2 | run_agent, agent_init and store names of other lanes |
| hermes_cli/test_auth_codex_provider, _quota_probe, _self_heal | 2, 11, 2 | hermes_cli/auth_codex.py (lane 29); not diagnosed |
| hermes_cli/test_codex_models | 2 | Codex model catalog, not this lane's file; not diagnosed |
| hermes_cli/test_goal_judge_fallback | 2 | no session store in this tree (44 failed before the import fix) |
| plugins/blackbox/test_aux_api_calls | 9 | old `hermes_state` guard name (8); one stale lambda in the title test, not diagnosed |
| transports/test_codex_app_server_runtime | 1 | the clean-merged codex_app_server.py wants a dispatcher-owned worker context; not run on the base, not diagnosed |
| test_route_id_correlation | 2 | old `hermes_state` guard name |

Not run: tests/persistence_sqlite, tests/run_agent (conftest does not import: `_block_real_claude_keychain`), tests/tui_gateway/test_codex_app_server_live_events, hermes_cli/test_sdk_lifecycle (no result), test_anthropic_keychain.
