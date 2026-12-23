# Lane 17 (agent-models) ledger, parity slice 2 (upstream v0.23.0)

Card t_ea52176a. Ours 387f58d33da3, theirs 2bd378ed1b8d, base 818c13be1dc4. Conflict fingerprint reproduced: `24cfa78d683c...`.
21 files, all resolved. No `extra_edits`, no deletions. Lint normalising (ruff 0.15.22, upstream's config, safe fixes) was used on all 21, so fork-only code in them also carries those fixes (`Optional` stays where upstream keeps it, `timezone.utc` became `UTC`, and so on).

## Files

- `agent/anthropic_adapter.py`: both. Upstream's `_common_betas()`, Kimi OAuth token provider and route-based OAuth check, with the fork's catalog-backed limits and thinking budget and `_accepts_forced_tool_choice`. The "no thinking for Haiku" check uses upstream's `_is_pre_thinking_haiku`, so Haiku 5.5 thinks adaptively and 4.5 and older do not.
- `agent/anthropic_message_convert.py`: upstream structure (signed routes, whole in-flight tool loop) with the fork's `preserve_thinking` / `thinking_window` put back. A flagged relay counts as a signed route for this decision only, and its window decides instead of the model: `contiguous` keeps every turn, `latest` keeps only the newest. The #317 cache-marker hoist now skips turns inside upstream's tool loop, because those are replayed unchanged. Risk: highest in the lane, see Checks.
- `agent/auxiliary_client.py`: both. The status and error-shape helpers moved to `agent/auxiliary_error_shapes.py` and the managed-local ones to `agent/auxiliary_managed_local.py`; the fork had not changed them. The fallback walk has upstream's route restore and failure report plus the fork's walk past a seat that rejects on context length (8f65041e23). Fork relay headers and gemini-bridge header merge kept.
- `agent/model_metadata.py`: both. The token memo uses upstream's bounded store. The fork's entry is `(pins, (dense, sparse, images, media), images)`: upstream's three-field shape, so its eviction code works on it. `_src_idx` stays unpriced beside upstream's `unpriced_replay_fields()`. The lazy prefix set and URL map are kept.
- `agent/credential_pool.py`: zero hunks after normalising, read through. Upstream's `failed_key`, frozen-config read and profile-owned seeding sit with the fork's Codex owner, Kimi, relay-quota and singleton-freshness code. The Codex and Kimi branches do not use `failed_key`; only the Nous branch does, as upstream. Copilot seeding left with upstream's move to the plugin profile.
- `agent/usage_pricing.py`: fork rate table and notional lanes, plus upstream's rejection of negative, NaN and infinite rates and its `-900k` suffix strip. Compared as data: no fork row changed and no upstream row is missing. 12 rows differ from upstream's price because the fork already carried its own.
- `providers/__init__.py`: upstream's collect, hosted-plugin and host-claim code on the fork's generation seam. `registry_generation()` returns `(counter, registry size)`, because `provider_seam.publish()` adds rows without calling `register_provider`. No `_PROVIDER_LIST_CACHE`.
- `providers/base.py`: field union. The fork-only fields from the later google plugin contract are grouped under one comment.
- `agent/codex_runtime.py`: both. Upstream's `final_response` and the fork's `persistent` are passed together at both call sites.
- `agent/transports/chat_completions.py`: upstream's reasoning-carrier table. The fork's `replays_reasoning_details` profile flag adds to it.
- `agent/reasoning_timeouts.py`: row union. `agent/reasoning_effort.py`: fork side. `agent/bedrock_adapter.py`: upstream's side in both hunks.
- `agent/codex_responses_adapter.py`, `agent/credential_pool_plugin.py`, `agent/models_dev.py`: zero hunks after normalising, no function lost. `is_github_responses` was replaced upstream by endpoint capabilities.
- `tests/agent/test_openai_ultrafast.py`: union. Two upstream tests were adapted and renamed because the fork bills differently on purpose: a `-900k` alias prices like its bare id on every host (`..._matches_the_bare_model_on_every_host`), and a Codex subscription turn is `estimated`, not `included` (`..._keeps_notional_accounting`).
- `tests/agent/test_run_agent_codex_responses.py`: fork side in the two hunks. Five Copilot tests left with their subject, as upstream did.
- `tests/agent/test_anthropic_adapter.py`: fork test body, upstream's lint form. `test_codex_xai_oauth_recovery.py`, `test_usage_pricing.py`: zero hunks after normalising.

## Registry features

- row 29 (no plugin discovery at import): survived in `agent/model_metadata.py` and `providers/__init__.py`. Importing `agent.model_metadata` left `providers._discovered` False, and the first read then found 50 profiles. It still depends on lane 10, see the first follow-up.
- row 30 (generation seam): survived in `providers/__init__.py`. The registries are still guarded facades and the list memo is still held per generation.

## Follow-ups for other lanes

- FOLLOWUP: hermes_cli/models_catalog_static.py (lane 10) needs upstream's module-level `sync_plugin_provider_catalog()` call left out, as the fork has it (the `Fork: NO import-time` comment). With upstream's call in place, importing hermes_cli.models runs plugin discovery at import and breaks registry row 29; tests/providers/test_fork_canary_plugin_discovery_not_at_import.py goes red.
- FOLLOWUP: agent/message_sanitization.py, agent/turn_context.py and agent/context_compressor.py (lane 23) need the fork's contiguous-window accounting kept: `stale_thinking_reaches_wire(..., requested_provider)` ends in `resolve_preserve_thinking(...)`, and the compressor asks through `_route_owner`. Upstream's version drops both with no error. Kept thinking on the Claude relay lanes is then not counted, so compaction fires late. Guard: tests/agent/test_thinking_cache_prefix_stability.py, the last two tests.
- FOLLOWUP: 12 upstream tests (no lane) do `monkeypatch.setattr(providers, "_PROVIDER_LIST_CACHE", None)`, which raises AttributeError: the fork keeps that memo on the provider_seam generation (row 30, tests/providers/test_provider_list_memo_identity.py asserts the name is absent). Drop the line, and where the test also pops or clears a registry, save `provider_seam.current()` and `provider_seam._restore()` it: tests/agent/test_account_usage_fetch.py, tests/agent/test_aux_alias_home_scope.py, tests/agent/test_models_dev_provider_capabilities.py, tests/hermes_cli/test_api_key_providers.py, tests/hermes_cli/test_auth_registry_home_scope.py, tests/hermes_cli/test_auth_registry_profile_rows.py, tests/hermes_cli/test_external_process_auth_status.py, tests/hermes_cli/test_provider_plugin_alias_identity.py, tests/hermes_cli/test_static_models_home_scope.py, tests/providers/test_profile_miss_ttl.py, tests/providers/test_registry_home_scope.py, tests/tools/test_delegation_profile_route.py
- FOLLOWUP: 9 upstream tests (no lane) assign `providers._PROVIDER_LIST_CACHE = None`. It does not raise, but it creates the attribute and can turn test_provider_list_memo_identity.py red in the same process. Those that pop registry rows also hit `TypeError: additive container`. Same fix: tests/agent/test_endpoint_profile_seams.py, tests/agent/test_moa_slot_request_headers.py, tests/agent/test_provider_hook_policy.py, tests/agent/test_provider_wire_seams.py, tests/agent/test_reasoning_gate_claimed_hosts.py, tests/hermes_cli/test_profile_model_id_seam.py, tests/hermes_cli/test_profile_setup_login_seams.py, tests/hermes_cli/test_runtime_api_mode_profile_default.py, tests/providers/test_profile_host_seams.py
- FOLLOWUP: tests/agent/test_auxiliary_named_custom_providers.py (no lane) test_main_resolves_plugin_provider_alias removes registry rows in teardown and hits `TypeError: additive container`. Restore the provider_seam generation instead.
- FOLLOWUP: tests/agent/test_token_memo_lru_budget.py (no lane) counts calls of `_estimate_message_tokens_without_images`, which the fork's dense/sparse estimator does not call. Patch `_estimate_message_dense_sparse` instead; with that one change the whole file passed in the probe.
- FOLLOWUP: tests/agent/test_preserved_thinking_flag.py (no lane) has two fork assertions upstream's contract changed: test_binding_controls_never_sent_without_adaptive_thinking must use claude-haiku-4-5 (Haiku 5.5 now thinks adaptively), and test_other_third_party_endpoint_still_strips_when_flag_off must use an unknown relay host (MiniMax is now a signed route). Both passed in the probe with those edits.
- FOLLOWUP: tests/agent/test_aux_cache_isolation.py (TestRuntimeMainIsolation) and tests/agent/test_fallback_syncs_aux_runtime.py (no lane) read `_RUNTIME_MAIN_PROVIDER` / `_RUNTIME_MAIN_MODEL`, which upstream removed. Read `_runtime_main_value("provider")` / `("model")`. tests/agent/test_aux_runtime_main_context_only.py asserts the globals stay gone.
- FOLLOWUP: tests/agent/test_aux_resolver_api_mode.py (no lane) stubs a profile as a SimpleNamespace without `name`, `ambient_credentials`, `auth_type` or `env_vars`; `_profile_credentials_bypass_custom` now reads them. Use a real ProviderProfile.
- FOLLOWUP: tests/agent/transports/test_codex_transport_cron_scope.py (no lane) line 82 expects the system prompt in `instructions`; the fork sends it as a `developer` input message (t_cc446f44). Adapt the assertion.

## For the operator

- No decision is needed. One behaviour change to know about: signed thinking is now replayed to MiniMax, Bedrock, Vertex and Foundry, and on models that do not keep prior thinking the whole in-flight tool loop is replayed. This is upstream's, and extends ruling 14. The fork's flagged relays keep their own window.

## Checks

    conflict markers in the 21 files: 0
    py_compile: 21 of 21
    ruff F821/E9 on the 21 files: passed
    ruff 0.15.22 with upstream's ruff.toml: 4 findings, all in fork-only code, left (ruling 17)
    names on one side and missing from the result: only moved or removed ones explained above
    imports of first-party names in the source files: all resolve against the staged tree

No test suite was run on an assembled tree; there is none yet. Selected test files ran in a throwaway probe tree (not committed): the staged merge, with other lanes' unresolved files filled in by a mechanical union, by upstream's text, or from the pushed lanes 05 and 14. That tree is not the assembled one.

- The fork's cache-prefix tests (`test_thinking_cache_prefix_stability.py`): the replay, kill-switch, byte-identity and golden-hash tests pass. The two compaction tests failed with upstream's text in lane 23's files. With the fork's text there one passed; the other then stopped on `_route_owner`, which is also set outside this lane. See the second follow-up.
- Upstream's `test_anthropic_signed_platform_replay.py`: no failures.
- `test_anthropic_preserved_thinking_replay.py`: its estimate and rejected-thinking tests could not run (state database signature mismatch in another lane's file). Run it first after assembly.
- Agent-loop tests in `test_run_agent_codex_responses.py` and `test_reasoning_only_stop_persistence.py` could not run either (`_stage_turn_user_message` mismatch in another lane's file).
- The other failures I looked at came from filled-in files, from test isolation, or from the stale tests listed above. Not every failure in the broader runs was traced one by one.
