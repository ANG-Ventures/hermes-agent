# Lane 18 WIP (t_bf9d9b20), stopped for the gpu-box power-down 2026-12-23

WIP only: do not assemble from this branch. Final branch name stays parity/s3/lane-18 (one commit on 3307790714c3, no NOTES file).

## Files done (all 14 lane files: 0 markers, compile), plus 3 extra_edits
Lane files: agent/{acp_client,aux_accounting,auxiliary_client,auxiliary_health,auxiliary_hooks,bedrock_adapter,client_lifecycle,codex_headers,codex_responses_adapter,codex_runtime}.py, agent/transports/{chat_completions,codex}.py, tests/agent/{test_codex_xai_oauth_recovery,test_run_agent_codex_responses}.py
extra_edits: agent/auxiliary_error_policy.py, agent/auxiliary_profile_gates.py (new upstream modules, taken from the staged merge tree and edited), hermes_cli/goal_judge_chain.py (imported aux predicates that upstream removed; now classifies through auxiliary_error_policy).

## Files left
None to resolve. Open work on them:
1. agent/transports/codex.py: _CODEX_INSTRUCTIONS_STUB and responses_system_prompt are gone. Clean test files import both (tests/agent/test_codex_no_tools_nonetype.py, tests/agent/transports/test_codex_transport.py) and the fork side of agent/conversation_loop.py (lane 38) imports the second. Upstream sends the prompt as a developer item for gpt-6.2+ only and drops `instructions`; the fork (t_cc446f44) did it for every model on the Codex backend with a stub. NOT DECIDED: restore the fork behaviour, or take upstream's and update the tests + FOLLOWUP lane 38. The fork test for request_overrides instructions/input also differs from upstream's keep_instructions behaviour.
2. tests/agent/test_lcm_context_window_fallback.py: 3 fails, it calls aux._is_context_length_error / _is_transient_transport_error. Now aux_errors.is_context_length_error; the no-retry rule is in _should_retry_same_provider. Repoint the tests.
3. tests/agent/test_auxiliary_pool_exhausted_fallback.py (calls _is_pool_exhausted_error; now FailoverReason.pool_exhausted -> "sub pool exhausted") and test_auxiliary_client.py / test_auxiliary_auth_rung_fallthrough.py / test_auxiliary_error_classification.py: not run.
4. tests/agent/test_auxiliary_error_policy.py: 5 fails NOT diagnosed: test_compression_behaviour[gemini-prompt-blocked], test_streamed_provider_refusal_is_not_resent_non_streaming[sync,async], test_tls_certificate_failure_keeps_..., test_relay_connection_reset_502_keeps_... Two errors in that run were lane-owned (agent.models_dev lookup_models_dev_context_any_provider); do not assume the rest are.
5. aux_accounting passes **unknown_flags to store.usage.record_auxiliary_usage (lane 44's note says it accepts them; the staged tree's signature does not yet). BLOCKED-BY lane 44 until assembled.
6. Unread by a test: codex_runtime.py, client_lifecycle.py (credential_refresh_lock returns the fork's route_lock), ACP refusal marker (registry row 82), goal_judge_chain.py.
7. codex_runtime.py _record_codex_app_server_compaction: the fork put note_compaction in a `with suppress` that swallowed the following `if not token_usage_last` block into it. Carried as the fork had it; check it is intended.
8. Not written: ledger docs/sync/review/ledger-20261222-s3/lane-18.md and lane-18.json; moved_functions answers (_is_transient_transport_error, _FALLBACK_REASONS: both dropped, replaced by classify_api_error via auxiliary_error_policy, 49165bcaff4).

## Test result so far (gpu-box, taskset 0-15, scaffold tree with other lanes' files grafted test-only)
test_auxiliary_error_policy + test_lcm_context_window_fallback + test_aux_relay_deploy_drain: 8 failed, 144 passed. No other test file has run. test_aux_relay_deploy_drain: all passed.

## Design decisions in auxiliary_client.py
- Upstream's classify_api_error ladder is the base. Fork behaviour put back: relay deploy-drain / lane-door wait around the primary call, sub pool exhausted fallback label, context-length fallback without quarantine (skip_lanes replaces skip_indices/skip_routes, window_miss picks the main-agent model for explicit providers), {provider: auto} chain entry, single-attempt mode, cost sink, response_validator, route ids, kimi oauth.
- PROFILE_REASONING_KEYS / contains_profile_reasoning_fields are now the shared agent.reasoning_effort table.
- Per-request client timeouts stay on the fork's with_options path plus upstream's anthropic_kwargs["timeout"].

Test env: uv sync --frozen --no-install-project --all-groups gave pytest, openai and anthropic. The scaffold alone does not import: other lanes' fork names are missing (error_classifier, reasoning_effort, usage_pricing, message_sanitization, model_metadata).

# Run 2 (run 126526, msa2-3), parked by the operator 2026-12-23 about 01:00 PST

No code changed in this run and NO test ran. The 17 code/test files are the same as in f9da8fd5c269. Files left to resolve: none.

## Decision on open item 1 (not applied yet)
Take upstream's form of the Codex system-prompt move. Upstream a41b998c310 is its own version of the fork's t_cc446f44 (doctrine D2: upstream's copy is canonical). `_CODEX_INSTRUCTIONS_STUB` and `responses_system_prompt` stay gone. The fork's measurement was on gpt-6.2-sol, which upstream covers.
What changes against the fork, for the ledger:
- a model older than gpt-6.2 on the Codex backend keeps `instructions` (the fork moved it for every model there);
- gpt-6.2+ on other non-xAI Responses routes gets the developer item too (the fork left those alone);
- no stub is sent, `instructions` is absent;
- with an `instructions` override the prompt goes as the developer item AND the override as `instructions` (the fork sent only the override).
The guard for an `extra_body` input override stays, it is a fork delta already in agent/transports/codex.py.
To do for it:
- extra_edits (no lane lists them): tests/agent/test_codex_no_tools_nonetype.py (gpt-5.5 keeps `instructions`), and in tests/agent/transports/test_codex_transport.py the four tests test_codex_backend_system_prompt_rides_input_not_instructions, ..._prompt_override_keeps_caller_wire_shape, ..._moved_system_prompt_is_harmony_sanitized, test_system_prompt_readers_report_developer_item_not_stub.
- FOLLOWUP lane 38: agent/conversation_loop.py `_system_prompt_for_hooks` takes upstream's body (extract_developer_prompt), not the fork's responses_system_prompt import.

## Test tree recipe (rebuilt on msa2-3, imports resolve)
1. Worktree `test` at 3307790714c3, stage the merge (fingerprint cfc9b604... matched), copy the lane files in, run scaffold.sh 18 (w-tools.tgz).
2. Copy the other lanes' `parity/s3/lane-NN-wip` files over it, skipping files with markers or that do not compile (28 branches; none yet for lanes 28, 31, 33, 35, 36, 38).
3. For those missing lanes use w-tools: graft.py for agent/{error_classifier,reasoning_effort,model_metadata,models_dev,message_sanitization}.py; graft_p.py for agent/usage_pricing.py (graft.py's result fails with `_SNAPSHOTS is not defined`); git merge-file --union for agent/errors.py; pick.py for agent/agent_init.py `_resolve_per_model_threshold`, agent/turn_context.py `age_resumed_confirmations`, run_agent.py `SwapOutcome`, agent/conversation_loop.py `merge_session_cost_status`. Use the lanes' real files instead once they are pushed. The scripts expect `repo` as a link to `test`, and a `mrg/agent` folder.
4. `uv sync --frozen --no-install-project --extra all --group dev --python 3.14`.
After this imps.py prints no missing name for the lane's files. That proves imports only.

## Left, in order
1. Apply the decision above.
2. Run the 3 files from run 1 again, diagnose the 5 reds in test_auxiliary_error_policy.py, repoint the 3 in test_lcm_context_window_fallback.py.
3. Run the lane's other tests: about 630 test files name a lane module, 420 of them in tests/agent. Start with the aux, codex, bedrock, acp and transports files.
4. Open items 3, 5, 6, 7 of run 1.
5. Ledger lane-18.md, manifest lane-18.json, then the final branch parity/s3/lane-18 (one commit on 3307790714c3, no NOTES file).
