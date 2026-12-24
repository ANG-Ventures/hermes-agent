# Lane 20 (providers), card t_688669c6

21 files / 53 hunks resolved. Conflict fingerprint matched the brief (cfc9b604...). Base 3307790714c3, theirs 8868ca718caa.
The commit is not buildable alone.

## Files

| File | Choice | Residual risk |
|---|---|---|
| providers/__init__.py | upstream's discovery split and home layers; the fork's generation seam kept in `list_providers`, `get_provider_profile`, `_exec_plugin_module` (replay). No `_PROVIDER_LIST_CACHE`: the list is memoised per generation. R3-3 guard `_FORK_OWNED_NAMES` | a test that touches `_PROVIDER_LIST_CACHE` fails; the ones found are in extra_edits |
| providers/base.py | union: upstream's fields and types, the fork's `max_request_body_bytes` and reasoning fields | none known |
| hermes_cli/models.py | union, see D1 to D4 | needs lane 36's ASTRA_BASE_IDS |
| hermes_cli/models_catalog_static.py | union: upstream's new models added, the fork's `-fast` SKUs and older Claude ids kept (D5). Ultrafast ids come from the fork's contract table, which already has all four upstream ids | none known |
| agent/gemini_model_family.py, agent/gemini_urls.py | upstream's, byte for byte. The fork-only lines were older wording of the same helper, no behaviour lost | none known |
| hermes_cli/inventory.py | upstream's payload builders; the fork's `apply_picker_prefs`, excluded-provider filter and route-aware capability re-applied | none known |
| hermes_cli/runtime_provider.py | upstream's structure; the fork's `_getenv` (profile-scoped) kept where the fork uses it. `_explicit_api_key_provider` is upstream's: `provider_env_base_url` does that read now | none known |
| hermes_cli/config_providers.py | upstream's; the fork's known provider keys kept | none known |
| hermes_cli/context_switch_guard.py | upstream's; transcript read through `db.messages.read_conversation` (R3-1), the fork's non-blocking session lookup kept | none known |
| hermes_cli/fallback_config.py | upstream's located entries and warn-once; the fork's `{source: name}` expansion is an `expand_sources` flag of the same iterator. A source entry is not reported as dropped | none known |
| hermes_cli/model_catalog.py | upstream's fetch; the fork's test-run gate kept (returns the failed marker) | none known |
| hermes_cli/providers.py | upstream's `get_provider` covers the fork's plugin env-var fix, so the fork's copy is dropped; overlay table stays a seam facade | xai-oauth base URL follows upstream (cli-chat-proxy.grok.com), OPERATOR-DECISION below |
| hermes_cli/web_routers/models.py | upstream's; the fork's `apply_picker_prefs` on desktop picker opens kept | none known |
| plugins/model-providers/anthropic/__init__.py | union of profile fields | none known |
| tests/hermes_cli/test_inventory_pricing.py, test_list_picker_providers.py, test_ollama_cloud_auth.py, test_runtime_provider_resolution.py | union, minus tests upstream deleted that the fork never changed (listed below) | none known |
| tests/hermes_cli/test_gpt6_tiers_registration.py | the fork's 900k contract tests plus upstream's new offline-default test. Upstream deleted two of them as low value (dd1d09a0693); kept because they guard fork values. One stale equality removed | see the test table |
| tests/plugins/model_providers/test_solstice_profile.py | replaced by the R3-3 test: the fork's google-ai-ultra answers to its name and the solstice names, the catalog plugin supplies gemini | none known |

## Decisions

- D1 A provider registered while the process runs reaches the picker. `CANONICAL_PROVIDERS` latched after its first read, so a later registration reached only the static table. This existed on the base; upstream's new sign-in tests exposed it ("Unknown provider" from the dashboard). `_ensure_canonical_extended` now runs again when `providers._REGISTRY_GENERATION` has moved. It fixed 7 router, 6 CLI login and 2 PKCE plugin tests.
- D2 `resolve_fast_mode_capability` answers bedrock from upstream's `bedrock_fast_mode_overrides`. The fork sends every tier through this resolver, so without it upstream's Bedrock Ultrafast could never reach a request.
- D3 `_cpa_effective_base_url` imports `provider_env_base_url` from `auth_declared_providers`. Upstream removed `auth._provider_env_base_url`; the ImportError was swallowed and cpa lost its fast tiers.
- D4 The tier guard stays: an unknown tier (flex, default) never becomes a paid one, and a proxied route never gets ultrafast.
- D5 openai-api's first model stays gpt-6.1-sol and the silent default stays z-ai/glm-5.2 (R6). The plugin catalog sync does not run at import.
- OPERATOR-DECISION: `xai-oauth` now points at https://cli-chat-proxy.grok.com/v1 (upstream de18c4b4153, "route subscription inference through Grok Build proxy"); the fork had https://api.x.ai/v1. Taken because the fork never changed that line and upstream's auth, header and adapter code expects the proxy host. No live xAI call was made: check one Grok sub turn at rollout. XAI_BASE_URL is the override.

## Names gone from the fork's side

The fork never changed any of these; upstream deleted them, and nothing in the staged tree imports them.
- hermes_cli/models.py `_deepinfra_env` (0bd1c490f0e), `static_catalog_providers` (dcf528edcf0, lives in models_catalog_static.py); hermes_cli/inventory.py `_apply_custom_aliases` (0caf61ffcb1).
- Tests: test_apply_pricing_window_plan_drops_prices_and_stamps_plan_usage (00755418479); test_passthrough_kwargs_to_base, test_unsynced_new_model_sorts_first, test_single_char_placeholder_key_also_exempted, test_host_derived_key_skips_already_handled_vendors, test_resolve_runtime_provider_lmstudio_uses_token_when_present, test_build_models_payload_no_max_models_returns_full_list (ffbe50cf1df); test_resolve_runtime_provider_gemini_explicit_api_mode_provider_guard (009e20cfc1d); test_create_client_profile_loads_in_process_and_its_sibling_stays_hosted (f0306ffd0c9).
- All 10 fork names that clean files import from this lane's files still exist. The `call_signature_breaks` row fits: `listed_canonical_providers` keeps its optional table argument.

## Fork behaviour carried, and the test that covers it

- Lazy plugin discovery (registry row 29): tests/providers/test_fork_canary_plugin_discovery_not_at_import.py, tests/hermes_cli/test_lazy_canonical_providers.py.
- Provider generation seam and refresh triggers (row 30): tests/test_provider_registry_seam.py. tests/fork_canaries/test_fork_canary_provider_seam.py was not run.
- Fallback chain sources and the pinned-child chain (row 41): tests/test_fallback_chain_derived_sources.py for the sources. The delegation half was not run here.
- google-ai-ultra owns its name (R3-3): tests/plugins/model_providers/test_solstice_profile.py, test_google_ai_ultra.py.
- Late registration reaches the picker (D1): tests/hermes_cli/test_web_oauth_pkce_router.py, test_web_oauth_cli_login.py.
- Fast tiers, cpa route, no tier substitution: tests/cli/test_ultrafast_tier_decisions.py, test_codex_service_tier_table.py.
- Picker preferences and excluded providers: tests/hermes_cli/test_inventory.py.
- NO-GUARD: Bedrock in `resolve_fast_mode_capability` (D2). tests/agent/test_bedrock_ultrafast.py should cover it end to end but is blocked by lane 32. A direct call returned ultrafast for the exact us-east-1 route and nothing for us-west-2 or priority.
- NO-GUARD: the bundled-module replay in `_exec_plugin_module`; I found no test that names it.
- NO-GUARD: `hermes_cli/runtime_provider.py` `_getenv` against upstream's `get_secret_str`: no test was checked by reverting it.

None of these tests was checked by reverting the fork behaviour, except D1, whose tests were red before the change.

## Follow-ups

- FOLLOWUP: `tests/providers/test_registry_home_scope.py`, the registry reset. lane 02: drop `_PROVIDER_LIST_CACHE` and the `.clear()` calls (the fork's provider tables are additive facades without a list cache). Use `keep_generation(monkeypatch, empty=("_REGISTRY", "_ALIASES"))` from tests/provider_generation.py.
- FOLLOWUP: `tests/_fixtures/provider_registry_isolation.py`, whole file. lane 02 (branch parity/s3/lane-02-wip) edits this file too. Both versions only skip `_PROVIDER_LIST_CACHE`; on the fork they do the same thing. Take either one, not a union.
- FOLLOWUP: `tests/conftest.py`, _pin_codex_context_policy_advertised. lane 02: keep this fork autouse fixture (it is in parity/s3/lane-02-wip). Without it tests/hermes_cli/test_gpt6_tiers_registration.py has 3 red tests, because the runtime default policy `large` hides the -900k picker rows.
- FOLLOWUP: `agent/models_dev.py`, the models-dev-refresh thread start. lane 36: keep the fork's `target=contextvars.copy_context().run` (it is in parity/s3/lane-36-wip). Test: tests/hermes_cli/test_inventory_pricing.py::test_cold_models_dev_background_warm_keeps_the_callers_profile.
- FOLLOWUP: `agent/reasoning_effort.py`, ASTRA_BASE_IDS. lane 36: keep the fork's name (it is in parity/s3/lane-36-wip). agent/model_identity.py imports it, and the slot names of the Codex tier table do not resolve without it. Test: tests/cli/test_codex_service_tier_table.py.
- FOLLOWUP: `agent/model_metadata.py`, _CODEX_OAUTH_CONTEXT_FALLBACK. lane 36: gpt-6.1-sol must be 500_000 (upstream #155735; it is in parity/s3/lane-36-wip). Test: test_gpt6_tiers_registration.py::test_gpt61_tier_mates_share_the_codex_offline_default.
- FOLLOWUP: `acp_adapter/gateway_session_meta.py`, line 107, the speed picker. lane 43 or 50 (no lane owns the file): replace `model_supports_fast_mode(info.get('model'), provider=..., base_url=...)` with the route verdict, as agent/fast_mode.py does: `resolve_fast_mode_capability(model=..., provider=..., api_mode=info.get('api_mode') or infer_api_mode_from_provider(info.get('provider')), base_url=...).supported`. tests/cli/test_fast_route_capability.py::test_request_enforcement_call_sites_do_not_use_model_only_wrapper forbids the model-only wrapper.
- FOLLOWUP: `website or apps/docs static model catalog JSON`, generated manifest. assembler: rebuild it with the repo's model catalog build script after all lanes are in. 2 tests of tests/hermes_cli/test_model_catalog.py compare it with the curated lists.

## Extra edits

Tests and fixtures only. They move upstream tests off `.pop()`, `.clear()` and `_PROVIDER_LIST_CACHE`, which the fork's additive provider tables refuse. No lane table entry has them. At 02:20 PST only lane 02's wip branch touched one of them (provider_registry_isolation.py, see the follow-up).

- tests/_fixtures/pooled_state_reset.py
- tests/_fixtures/provider_registry_isolation.py
- tests/agent/subagents/test_delegation_provider_selection.py
- tests/agent/test_account_usage_policy.py
- tests/agent/test_auxiliary_max_tokens_profile_optin.py
- tests/agent/test_credential_pool_logins.py
- tests/agent/test_init_fallback_on_client_error.py
- tests/agent/test_model_http_client_creation.py
- tests/agent/test_prompt_cache_clock_process_route.py
- tests/gateway/test_session_oauth_override.py
- tests/hermes_cli/test_auth_oauth_pkce_plugin.py
- tests/hermes_cli/test_codex_leftover_vendor_base_url.py
- tests/hermes_cli/test_context_switch_guard.py
- tests/hermes_cli/test_external_process_override_fallback.py
- tests/hermes_cli/test_external_process_picker_auth.py
- tests/hermes_cli/test_inventory.py
- tests/hermes_cli/test_model_switch_overlay_provider_id.py
- tests/hermes_cli/test_models_process_fingerprint.py
- tests/hermes_cli/test_models_relay_base_url.py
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

## Tests

Run through test-gate, one file at a time, on ci, ace-ai and ace-media, in a half-merged tree: other lanes' files on upstream's side, with stand-ins for lanes 29 and 36. The kanban fixtures were removed from tests/hermes_cli/conftest.py in that tree only. test_gpt6_tiers_registration.py and test_list_picker_providers.py were last run with the wip files of lanes 29, 32 and 36 laid over that tree; the other blocked files were not re-run that way because every test host was busy. Last result per file; some files ran before the last edits to hermes_cli/models.py (D1, D2). Files re-run after D1: the three sign-in files, provider_registry_seam, lazy_canonical_providers, static_models_home_scope, models_catalog_late_plugin_provider, inventory. After D2: ultrafast_tier_decisions, fast_route_capability, bedrock_ultrafast, models, inventory_pricing. All other test files that name these modules: not run (ruling of 01:20).

| Test file | Result | Class of the reds |
|---|---|---|
| tests/agent/subagents/test_delegation_provider_selection.py | 2 passed |  |
| tests/agent/test_account_usage_policy.py | 37 passed |  |
| tests/agent/test_auxiliary_max_tokens_profile_optin.py | 2 passed |  |
| tests/agent/test_bedrock_ultrafast.py | 12 failed, 3 passed | BLOCKED-BY lane 32 (provider_routing_agent_kwargs), all 12 |
| tests/agent/test_credential_pool_logins.py | 2 passed |  |
| tests/agent/test_init_fallback_on_client_error.py | 3 failed, 1 passed | BLOCKED-BY lane 36 (agent/usage_pricing.py) |
| tests/agent/test_model_http_client_creation.py | 4 passed |  |
| tests/agent/test_prompt_cache_clock_process_route.py | 2 failed | BLOCKED-BY lane 36 (agent/usage_pricing.py) |
| tests/cli/test_codex_service_tier_table.py | 13 failed, 50 passed | BLOCKED-BY lane 36 (ASTRA_BASE_IDS), 33 and 43 (agent_init, tui_gateway.server) |
| tests/cli/test_fast_mode_overrides.py | 15 failed, 37 passed | ImportError/AttributeError on gateway, run_agent, conversation_loop and cli names of other lanes; a few plain assertion failures NOT TRACED |
| tests/cli/test_fast_route_capability.py | 2 failed, 19 passed | one is the Anthropic adapter's own model list (lane 36), one is acp_adapter/gateway_session_meta.py, FOLLOWUP |
| tests/cli/test_ultrafast_tier_decisions.py | 25 passed |  |
| tests/gateway/test_session_oauth_override.py | 1 error | BLOCKED-BY lane 32 (gateway/run_config_loaders.py), not collected |
| tests/hermes_cli/test_auth_oauth_pkce_plugin.py | 1 failed, 13 passed, 1 skipped | BLOCKED-BY lane 32 (provider_routing_agent_kwargs) |
| tests/hermes_cli/test_codex_leftover_vendor_base_url.py | 17 passed |  |
| tests/hermes_cli/test_context_switch_guard.py | 5 passed |  |
| tests/hermes_cli/test_external_process_override_fallback.py | 3 passed |  |
| tests/hermes_cli/test_external_process_picker_auth.py | 5 passed |  |
| tests/hermes_cli/test_google_left_core_predicate.py | 21 passed |  |
| tests/hermes_cli/test_gpt6_tiers_registration.py | 4 failed, 3 passed | run with lane 36 wip files: 3 need the lane 02 conftest pin, FOLLOWUP; the 4th was a stale equality (6.1-sol now 500K, 6-sol 272K), line removed AFTER this run, not re-run |
| tests/hermes_cli/test_inventory.py | 26 passed |  |
| tests/hermes_cli/test_inventory_pricing.py | 1 failed, 25 passed | BLOCKED-BY lane 36 (agent/models_dev.py), FOLLOWUP |
| tests/hermes_cli/test_lazy_canonical_providers.py | 19 passed |  |
| tests/hermes_cli/test_list_picker_providers.py | 18 passed |  |
| tests/hermes_cli/test_model_cache_swr.py | 19 passed |  |
| tests/hermes_cli/test_model_catalog.py | 2 failed, 27 passed | generated manifest, FOLLOWUP (assembler) |
| tests/hermes_cli/test_model_switch_overlay_provider_id.py | 1 failed | BLOCKED-BY lane 36 (hermes_cli/model_switch.py) |
| tests/hermes_cli/test_models.py | 78 passed |  |
| tests/hermes_cli/test_models_catalog_late_plugin_provider.py | 1 passed |  |
| tests/hermes_cli/test_models_process_fingerprint.py | 3 passed |  |
| tests/hermes_cli/test_models_relay_base_url.py | 12 passed |  |
| tests/hermes_cli/test_oauth_core_seams.py | 23 passed |  |
| tests/hermes_cli/test_ollama_cloud_auth.py | 16 passed |  |
| tests/hermes_cli/test_plugin_host_mixed_profiles.py | 1 passed, 1 warning |  |
| tests/hermes_cli/test_provider_discovery_in_progress.py | 1 passed |  |
| tests/hermes_cli/test_runtime_provider_resolution.py | 91 passed |  |
| tests/hermes_cli/test_sdk_lifecycle.py | 32 passed, 42 warnings |  |
| tests/hermes_cli/test_static_models_home_scope.py | 1 passed |  |
| tests/hermes_cli/test_status_report_contract.py | 2 failed | BLOCKED-BY lane 32 (gateway/run_config_loaders.py) |
| tests/hermes_cli/test_web_oauth_cli_login.py | 11 passed, 1 warning |  |
| tests/hermes_cli/test_web_oauth_pkce_router.py | 10 passed (rc 0; the summary line was lost to a binary byte in the log) |  |
| tests/plugins/model_providers/test_google_ai_ultra.py | 38 passed |  |
| tests/providers/test_auth_registry_import_order.py | 1 passed |  |
| tests/providers/test_auth_registry_lazy_mirror.py | 1 passed |  |
| tests/providers/test_auth_registry_mid_discovery.py | 3 passed |  |
| tests/providers/test_e2e_wiring.py | 1 passed |  |
| tests/providers/test_entry_point_discovery.py | 5 passed |  |
| tests/providers/test_fetch_models_base_url.py | 7 passed |  |
| tests/providers/test_fork_canary_plugin_discovery_not_at_import.py | 2 passed |  |
| tests/providers/test_google_cutover_surface.py | 1 passed |  |
| tests/providers/test_installed_plugin_discovery.py | 9 passed |  |
| tests/providers/test_meta_ai_profile.py | 4 passed |  |
| tests/providers/test_missing_credentials_hints.py | 8 passed |  |
| tests/providers/test_named_custom_reasoning.py | 6 passed |  |
| tests/providers/test_oauth_pkce_plugin.py | 4 passed |  |
| tests/providers/test_plugin_discovery.py | 3 passed |  |
| tests/providers/test_profile_home_layers.py | 2 passed |  |
| tests/providers/test_profile_host_seams.py | 6 passed |  |
| tests/providers/test_profile_miss_ttl.py | 5 passed |  |
| tests/providers/test_profile_wiring.py | 4 passed |  |
| tests/providers/test_provider_plugin_concurrent_scan.py | 3 passed |  |
| tests/providers/test_provider_plugin_update.py | 4 passed, 1 skipped |  |
| tests/providers/test_provider_profiles.py | 10 passed |  |
| tests/providers/test_provider_registry.py | 4 passed |  |
| tests/providers/test_provider_snapshot_lifetime.py | 5 passed |  |
| tests/providers/test_provider_snapshot_reclaim.py | 9 passed, 1 warning |  |
| tests/providers/test_recalled_provider_plugins.py | 15 passed |  |
| tests/providers/test_registry_home_scope.py | 3 errors | BLOCKED-BY lane 02, FOLLOWUP |
| tests/providers/test_runtime_base_url_hook.py | 25 passed |  |
| tests/providers/test_transport_parity.py | 2 passed |  |
| tests/test_fallback_chain_derived_sources.py | 18 passed |  |
| tests/test_provider_registry_seam.py | 34 passed |  |

## Checks before the push

Markers (all four tokens), compile, duplicate names, function names against both sides. "missing_fork" is explained above; "missing_upstream" is empty for every file.

    providers/__init__.py: markers=0 compiles dup=[] names=57
    hermes_cli/models.py: markers=0 compiles dup=[] names=171 missing_fork=['_deepinfra_env', 'static_catalog_providers'] new=['_registry_token']
    hermes_cli/models_catalog_static.py: markers=0 compiles dup=[] names=32
    agent/gemini_model_family.py: markers=0 compiles dup=[] names=9 SAME-AS-THEIRS
    agent/gemini_urls.py: markers=0 compiles dup=[] names=7 SAME-AS-THEIRS
    hermes_cli/inventory.py: markers=0 compiles dup=[] names=45 missing_fork=['_apply_custom_aliases']
    hermes_cli/runtime_provider.py: markers=0 compiles dup=[] names=100
    tests/hermes_cli/test_inventory_pricing.py: markers=0 compiles dup=[] names=26 missing_fork=['test_apply_pricing_window_plan_drops_prices_and_stamps_plan_usage']
    providers/base.py: markers=0 compiles dup=[] names=80
    hermes_cli/config_providers.py: markers=0 compiles dup=[] names=29
    hermes_cli/context_switch_guard.py: markers=0 compiles dup=[] names=5
    hermes_cli/fallback_config.py: markers=0 compiles dup=[] names=24 new=['_is_source_entry']
    hermes_cli/model_catalog.py: markers=0 compiles dup=[] names=40
    hermes_cli/providers.py: markers=0 compiles dup=[] names=35
    hermes_cli/web_routers/models.py: markers=0 compiles dup=[] names=15
    plugins/model-providers/anthropic/__init__.py: markers=0 compiles dup=[] names=3
    tests/hermes_cli/test_gpt6_tiers_registration.py: markers=0 compiles dup=[] names=7
    tests/hermes_cli/test_list_picker_providers.py: markers=0 compiles dup=[] names=23 missing_fork=['test_passthrough_kwargs_to_base']
    tests/hermes_cli/test_ollama_cloud_auth.py: markers=0 compiles dup=[] names=24 missing_fork=['TestResolveAliasSorting.test_unsynced_new_model_sorts_first']
    tests/hermes_cli/test_runtime_provider_resolution.py: markers=0 compiles dup=[] names=91 missing_fork=['TestCustomProviderPoolLoopbackNoKeyExemption.test_single_char_placeholder_key_also_exempted', 'test_host_derived_key_skips_already_handled_vendors', 'test_resolve_runtime_provider_gemini_explicit_api_mode_provider_guard', 'test_resolve_runtime_provider_lmstudio_uses_token_when_present']
    tests/plugins/model_providers/test_solstice_profile.py: markers=0 compiles dup=[] names=4 new=['test_installed_google_plugin_supplies_gemini_but_not_google_ai_ultra'] [not in theirs]
    tests/agent/test_account_usage_policy.py: markers=0 compiles dup=[] names=30 [not in ours]
    tests/agent/test_model_http_client_creation.py: markers=0 compiles dup=[] names=3 [not in ours]
    tests/hermes_cli/test_codex_leftover_vendor_base_url.py: markers=0 compiles dup=[] names=18 [not in ours]
    tests/hermes_cli/test_external_process_picker_auth.py: markers=0 compiles dup=[] names=4 [not in ours]
    tests/hermes_cli/test_status_report_contract.py: markers=0 compiles dup=[] names=7
    tests/agent/test_auxiliary_max_tokens_profile_optin.py: markers=0 compiles dup=[] names=5 [not in ours]
    tests/agent/test_prompt_cache_clock_process_route.py: markers=0 compiles dup=[] names=5 [not in ours]
    tests/hermes_cli/test_models_process_fingerprint.py: markers=0 compiles dup=[] names=5 [not in ours]
    tests/agent/test_init_fallback_on_client_error.py: markers=0 compiles dup=[] names=13 [not in ours]
    tests/hermes_cli/test_inventory.py: markers=0 compiles dup=[] names=33 missing_fork=['test_build_models_payload_no_max_models_returns_full_list']
    tests/hermes_cli/test_model_switch_overlay_provider_id.py: markers=0 compiles dup=[] names=3 [not in ours]
    tests/providers/test_provider_plugin_concurrent_scan.py: markers=0 compiles dup=[] names=6 [not in ours]
    tests/providers/test_provider_plugin_update.py: markers=0 compiles dup=[] names=9 [not in ours]
    tests/providers/test_recalled_provider_plugins.py: markers=0 compiles dup=[] names=15 [not in ours]
    tests/_fixtures/provider_registry_isolation.py: markers=0 compiles dup=[] names=3 [not in ours]
    tests/hermes_cli/test_external_process_override_fallback.py: markers=0 compiles dup=[] names=7 [not in ours]
    tests/hermes_cli/test_context_switch_guard.py: markers=0 compiles dup=[] names=7
    tests/_fixtures/pooled_state_reset.py: markers=0 compiles dup=[] names=31 new=['drop_from_provider_seam'] [not in ours]
    tests/plugins/model_providers/test_google_ai_ultra.py: markers=0 compiles dup=[] names=14 missing_fork=['test_registers_ultra_and_leaves_fork_gemini_alone'] new=['test_registers_ultra_and_ships_no_bundled_gemini'] [not in theirs]
    tests/agent/subagents/test_delegation_provider_selection.py: markers=0 compiles dup=[] names=3 [not in ours]
    tests/agent/test_credential_pool_logins.py: markers=0 compiles dup=[] names=3 [not in ours]
    tests/gateway/test_session_oauth_override.py: markers=0 compiles dup=[] names=13 [not in ours]
    tests/hermes_cli/test_auth_oauth_pkce_plugin.py: markers=0 compiles dup=[] names=22 [not in ours]
    tests/hermes_cli/test_oauth_core_seams.py: markers=0 compiles dup=[] names=20 [not in ours]
    tests/hermes_cli/test_web_oauth_cli_login.py: markers=0 compiles dup=[] names=14 [not in ours]
    tests/hermes_cli/test_web_oauth_pkce_router.py: markers=0 compiles dup=[] names=19 [not in ours]
    tests/hermes_cli/test_plugin_host_mixed_profiles.py: markers=0 compiles dup=[] names=1 missing_fork=['test_create_client_profile_loads_in_process_and_its_sibling_stays_hosted']
    tests/hermes_cli/test_sdk_lifecycle.py: markers=0 compiles dup=[] names=18 [not in ours]
    tests/hermes_cli/test_models_relay_base_url.py: markers=0 compiles dup=[] names=10
    tests/providers/test_missing_credentials_hints.py: markers=0 compiles dup=[] names=12
    tests/provider_generation.py: markers=0 compiles dup=[] names=4 new=['drop_providers'] [not in theirs]
