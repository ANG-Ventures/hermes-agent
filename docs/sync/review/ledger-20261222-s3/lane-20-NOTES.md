# Lane 20 (providers), t_688669c6: PARKED, work in progress

Plain commit on 3307790714c3. NOT the final lane commit. The final branch is `parity/s3/lane-20`, one commit, with
`lane-20.md` + `lane-20.json` (resolved, deleted, extra_edits, followups) in this folder; neither is written yet.
Workspace on nas-fleet: `/srv/fleet/workspaces/default/t_688669c6` (`repo/` staged merge still open, scaffolded with
other lanes' files, so never commit from it wholesale; `tree/` test copy with extra throwaway overlays; `rt.sh`,
`undef.py`, `imps.py`, `fixov.py`, `logs/`, `results.txt`).

## Files done
All 21 lane files are resolved, have no markers and compile. Choices to put in the ledger:
- gemini_model_family.py, gemini_urls.py: upstream's (superset).
- models_catalog_static.py: fork's `-fast` SKUs and older Claude ids kept (ADD-KEEP); openai-api [0] stays gpt-6.1-sol;
  silent default stays z-ai/glm-5.2; plugin catalog sync does not run at import.
- model_catalog.py: upstream's fetch, plus the fork's PYTEST_CURRENT_TEST gate (returns FAILED).
- models.py: `_cpa_effective_base_url` now imports `provider_env_base_url` from `auth_declared_providers`. Upstream removed
  `auth._provider_env_base_url`; the ImportError was swallowed and cpa lost its fast tiers.
- test_solstice_profile.py: the R3-3 test: google-ai-ultra owns the solstice names, the catalog plugin supplies gemini.
- test_list_picker_providers.py: dropped test_passthrough_kwargs_to_base (upstream deleted it).

extra_edits (no lane owns them; list them in lane-20.json): tests only. They move upstream tests off `.pop()`/`.clear()`/
`_PROVIDER_LIST_CACHE`, which the fork's additive provider seam refuses.
- tests/agent/subagents/test_delegation_provider_selection.py
- tests/agent/test_account_usage_policy.py
- tests/agent/test_auxiliary_max_tokens_profile_optin.py
- tests/agent/test_credential_pool_logins.py
- tests/agent/test_init_fallback_on_client_error.py
- tests/agent/test_model_http_client_creation.py
- tests/agent/test_prompt_cache_clock_process_route.py
- tests/_fixtures/pooled_state_reset.py
- tests/_fixtures/provider_registry_isolation.py
- tests/gateway/test_session_oauth_override.py
- tests/hermes_cli/test_auth_oauth_pkce_plugin.py
- tests/hermes_cli/test_codex_leftover_vendor_base_url.py
- tests/hermes_cli/test_context_switch_guard.py
- tests/hermes_cli/test_external_process_override_fallback.py
- tests/hermes_cli/test_external_process_picker_auth.py
- tests/hermes_cli/test_inventory.py
- tests/hermes_cli/test_models_process_fingerprint.py
- tests/hermes_cli/test_models_relay_base_url.py
- tests/hermes_cli/test_model_switch_overlay_provider_id.py
- tests/hermes_cli/test_oauth_core_seams.py
- tests/hermes_cli/test_plugin_host_mixed_profiles.py
- tests/hermes_cli/test_sdk_lifecycle.py
- tests/hermes_cli/test_status_report_contract.py
- tests/hermes_cli/test_web_oauth_cli_login.py
- tests/hermes_cli/test_web_oauth_pkce_router.py
- tests/plugins/model_providers/test_google_ai_ultra.py
- tests/provider_generation.py
- tests/providers/test_missing_credentials_hints.py
- tests/providers/test_provider_plugin_concurrent_scan.py
- tests/providers/test_provider_plugin_update.py
- tests/providers/test_recalled_provider_plugins.py

## Tests run
test-gate --remote on ci, one file at a time, in a half-merged tree: other lanes' files on upstream's side, except
auth, model_switch, model_switch_providers, model_metadata, codex_models, usage_pricing (fork side of each hunk, missing
imports appended). The kanban fixtures were removed from tests/hermes_cli/conftest.py in that tree only.
Results are from the last run of each file; some ran before later edits. Rerun all of them on the final files.
- Lane test files: runtime_provider_resolution 91 pass; ollama_cloud_auth 16; solstice_profile 2; inventory_pricing 25 pass
  1 fail; list_picker_providers 17 pass 1 fail; gpt6_tiers_registration 4 pass 3 fail.
- Pass: provider_registry_seam 34, google_ai_ultra 38, models 78, inventory 26, lazy_canonical_providers 19,
  model_cache_swr 19, context_switch_guard 5, fallback_chain_derived_sources 18, ultrafast_tier_decisions 25,
  models_relay_base_url 12, oauth_core_seams 23, sdk_lifecycle 32, tests/providers/* except the one below.
- Fail, expected until assembly: test_model_catalog 2 (the generated manifest must be rebuilt).
- Fail, another lane's file: test_registry_home_scope 3 errors (lane 02 owns the test; `_PROVIDER_LIST_CACHE` and `.clear()`);
  status_report_contract 2 and session_oauth_override (gateway.run_config_loaders, lane 32);
  prompt_cache_clock_process_route 2 and init_fallback_on_client_error 3 (agent.usage_pricing, lane 36);
  model_switch_overlay_provider_id 1 (overlay of model_switch.py, lane 36).
- fast_mode_overrides 15 fail: ImportError/AttributeError on gateway, run_agent, conversation_loop and cli names; the few
  plain assertion failures were not traced. fast_route_capability 2 fail: line 219 is the adapter's own model list
  (lane 36), line 239 is acp_adapter/gateway_session_meta.py calling model_supports_fast_mode (no lane owns it).

## Left
1. codex_service_tier_table: 13 fail (was 23 before the models.py fix). Slot names do not resolve because
   agent/model_identity.py imports ASTRA_BASE_IDS from agent/reasoning_effort.py, which is on upstream's side in the test
   tree. Find its lane, overlay it, rerun; the tui_gateway.server and agent_init import errors are lanes 43 and 33.
2. web_oauth_pkce_router 7, web_oauth_cli_login 6, auth_oauth_pkce_plugin 3 fail. In the router test /start answers
   "Unknown provider". NOT diagnosed. In a probe a profile registered BEFORE the first CANONICAL_PROVIDERS read is listed.
   Unproven idea: one registered after it is not, because `_canonical_extended` latches in models.py. That is lane 20 code.
3. inventory_pricing::test_cold_models_dev_background_warm_keeps_the_callers_profile: the refresh thread in
   agent/models_dev.py (lane 36) loses the profile context. Follow-up for lane 36: keep the fork's context copy.
4. list_picker_providers::test_curated_openrouter_row...: probably an artifact of the import appended to the
   model_switch_providers.py overlay (lane 36). Confirm.
5. gpt6_tiers_registration: gpt-6.1-sol fallback is 900000, the fork test expects 872000 (agent/model_metadata.py, lane 36),
   and two list.index ValueErrors in the 900k tests, not traced.
6. Not run: the other test files that name these modules (about 495 match a wide grep).
7. Write lane-20.md and lane-20.json, make the one final commit, push parity/s3/lane-20, hand back (operator-read).
