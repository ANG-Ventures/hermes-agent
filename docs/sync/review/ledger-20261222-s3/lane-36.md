# Lane 36 (model-meta): ledger, parity slice 3

Card t_facccf29. Ours 3307790714c3, theirs 8868ca718caa, base 2bd378ed1b8d. Conflict fingerprint reproduced
(cfc9b604f4d8, git 2.53.0). 17 files, 60 hunks, all resolved by hand from the diff3 view. Nothing deleted.

## Files

- agent/model_metadata.py: upstream's structure (offline skip, llama.cpp, memo keys, catalog-driven `-900k` window) with
  the fork's Codex window policy, registry-row lane windows, codex-subscription proxy lanes, aggregator lookup, dense/sparse
  estimator, composition breakdown and media pricing. Risk: highest of the lane; see Behaviour below.
- agent/anthropic_adapter.py: fork family tables and unknown-newer rule (they contain upstream's 5.6 ids); upstream's
  redirect refusal, Bedrock auth pinning, `identity=` and text history for tool-free requests; `_common_betas()` kept.
- agent/usage_pricing.py: fork price table and unknown flags; upstream's cache-write tiers, priority tier and helpers.
  Added from upstream: Bedrock opus-5-6 / sonnet-5-6, gemini-helium, gemini-4-helium. Where the two tables disagree (GPT-5.6,
  o3, gemini-2.5-*, gemini-3.6-flash, argon/carbon after 2026-12-01) the fork's later-read rates stay. Upstream's
  `_SONNET_5_6` / `_FABLE_5_2` are row shorthands for its own table: not needed, the rates are present as rows.
- agent/reasoning_effort.py: union; upstream's `route_effort` under the fork's custom-entry policy; helium in the xhigh list.
- agent/models_dev.py, agent/reasoning_timeouts.py: union. The fork's any-provider context lookup no longer fetches offline.
- hermes_cli/model_switch.py: fork (slots, inline providers, probe_catalog, seam) plus upstream's alias credentials,
  overlay ids, moved helpers. Upstream's removal of `usage_notice` accepted; the gateway reads it with getattr.
- hermes_cli/model_switch_providers.py: fork seam snapshot `g`, exclusions and lane hiding plus upstream's reauth rows,
  incomplete-catalog set, local runtime row and curated OpenRouter read.
- Tests: union. Dropped because upstream removed them and the fork never changed them: test_vllm_max_model_len,
  test_vllm_context_length_key, TestEstimateTokensRough.test_empty_string, TestProviderMapping,
  TestExtractContext.test_valid_entry, test_probe_user_agent_sent_without_api_key. test_openai_ultrafast: one test carries
  both sides' changes under the name ..._keeps_notional_accounting.

## Behaviour to know when reading

1. A `-900k` pick now follows the account catalog (upstream): any slug whose row publishes a larger max gets it. Offline, the
   fork's measured caps stay (872K for gpt-6 sol/luna/astra and 6.1-terra; upstream says 900K). The bare-slug `large` policy
   is unchanged.
2. `strip_codex_context_variant_suffix` is syntactic (upstream), also for ids that are not eligible.
3. Offline table for bare gpt-6.1-sol: 272K -> 500K, the value the fork had already measured. Visible only under the
   `advertised` policy or for the unroutable -pro spelling.
4. Grok 4.20 window 2M -> 1M (upstream's correction).
5. A 1-hour cache write is priced at 2x input (upstream). This raises notional cost on Claude lanes that write at 1h; the
   subscription meter itself is unaffected.
6. Ultrafast prices use the turn's own time (`at`), as the fork's re-pricing needs; upstream read the wall clock.

## moved_functions

- `_CODEX_OAUTH_VERIFIED_ABOVE_ADVERTISED_PREFIXES`, `_EXACT`: kept here. They hold the fork's measured caps, and
  agent/model_identity.py imports the second one.
- `_validate_cached_context_length`: upstream's body is agent/model_metadata_cache.py::validate_cached_context_length. The
  fork name stays as a wrapper with the two rules that need the provider: no re-probe on a relay lane, aggregator self-heal.

## Fork names, call signatures

Every name under fork_names_clean_files_import_from_your_files exists. `switch_model(probe_catalog=)` and
`get_pricing_entry(at=)` are kept, so the three call_signature_breaks rows fit.

## Registry features

- row 29 (no plugin discovery at import): the lazy `_PROVIDER_PREFIXES` and URL map in agent/model_metadata.py are kept as they were.
- row 30 (provider seam): `refresh("typed")`, `refresh("picker")` and the snapshot kept in both model_switch files.
- row 44 (registry pins): `_inline_provider_matches_exact_id` and the one snapshot per listing kept. New upstream reauth and
  local-runtime rows do not read the registry containers.
Canary test_fork_canary_provider_seam.py cannot pass before lane 20 (`providers._REGISTRY`, runtime provider).

## extra_edits (owned by no lane)

New: tests/agent/test_parity_s3_model_meta_seams.py. Changed to the behaviour above: test_codex_context_policy,
test_gpt61_sol_900k, test_gpt62_support, test_token_memo_exact_key, test_codex_catalog_extended_context,
test_model_identity_installed, test_model_registry_codex_lane_window (all tests/agent). test_model_registry_meta_view: the
Copilot case is dropped with its subject (R3).

## Checks (run on the delivered files; no import needed)

- Conflict markers, all four tokens, 17 lane files + 9 extra test files: 0.
- Python compile: 26 of 26. The lane has no data files.
- Function, class and module-constant names against both sides (names.py, AST): no fork-only name lost; upstream-only names
  not taken: `_FABLE_5_2`, `_SONNET_5_6` (row shorthands, see usage_pricing above); in test_openai_ultrafast.py the two sides'
  test is one test under a joined name.
- Duplicate function or test names in one file: 0.
- Every delivered file is byte-identical to the resolution in the staged merge that the tests below ran on.

## Fork behaviour kept, and the test that fails without it

Proved by switching the behaviour off at run time and counting new reds in the staged tree:

- `large` Codex window policy: test_codex_context_policy, 25 new reds.
- registry-row Codex lane window: test_model_registry_codex_lane_window, 22 new reds.
- vendor attribution of proxy lanes: tests/plugins/blackbox/test_cpa_lane_attribution, 46 new reds.
- measured cost floor: test_usage_unknown_fleetreview_repro, 4 new reds.
- `prompt_tokens_unknown`: test_usage_unknown_contract, 3 new reds.
- Anthropic catalog rows sync: test_model_identity::test_union_follows_anthropic_overlay_refresh_without_restart.
- shared 3.5 chars per token: test_request_composition::test_chars_per_token_divisor_default_is_3_5.
- "configured but not listed" message: test_model_switch_configured_unlisted, 2 new reds.
- exact inline provider id: test_registry_pins_parity_regressions, 4 new reds.
- startup `-m` alias: test_startup_model_arg_alias, 4 new reds.
- alias pair for storage: test_model_alias_entry_points, 1 new reds.

Has a test that names it, but the test was not proved by switching the behaviour off: no re-probe on a relay lane, offline lookup, ultrafast priced
at the turn's time (all test_parity_s3_model_meta_seams); aggregator self-heal (test_model_metadata, `test_stale_aggregator_*`);
alias hot reload and degraded read (test_direct_alias_reload); provider exclusions (test_list_picker_providers).

- NO-GUARD: the fork's published rates that differ from upstream's (GPT-5.6, o3, gemini-2.5-*, gemini-3.6-flash, argon/carbon) were
  kept by a table comparison; no check was made that every such row has a test that pins it.
- NO-GUARD: `probe_catalog=` and the `refresh("typed")` / `refresh("picker")` seam calls. Their tests
  (test_model_slot_alias_contract, test_provider_registry_seam, test_fork_canary_provider_seam) were not run here.

## Tests

msa2-3, Python 3.14, staged merge plus the brief's scaffold and stand-ins for lanes 02, 20, 21, 29, 32, 35, through test-gate,
sandboxed HOME. This is evidence for this lane's files only. The 72 files below ran in ONE process, not one by one.

Final content, 72 files: 1347 passed, 45 failed, 3 errors, 1 xfailed. No red is traced to this lane's product code. The base
3307790714c3 was run for the red files that exist there; "base green" / "base red" below is that result.

Files with a red (passed / red):

- test_model_identity_installed 4/3: BASE RED too, the same three `test_slot_answers_like_its_target` cases. Not from the merge.
- test_model_switch_configured_unlisted 2/2 in the shared process, 4/0 alone: alias state left behind by an earlier file.
- test_codex_context_policy 64/4 (base green): lane 18 (autoraise x3), lane 29 (picker), see FOLLOWUP.
- test_gpt61_sol_900k 9/1 (base green): lane 29, picker list.
- test_gpt62_support 21/4 (not on base): upstream's codex_models (29) and models (20) stand-ins; read from the traces.
- test_model_metadata 163/1 (base green): lane 20, `providers._REGISTRY`.
- test_anthropic_limits_catalog 2/3 (base green): lane 20, the fork's `get_max_request_body_bytes` in the anthropic plugin.
- prompt_cache_lifecycle/test_rulings 5/2 (not on base): lane 20, providers/base.py lacks upstream's `prompt_cache_max_ttl` and
  `prompt_cache_markers_from_catalog`, so the nous plugin does not load.
- test_openai_ultrafast 51/3 (base green): lane 41 `_resolve_turn_agent_config(service_tier=)` x2; desktop surfaces, lane 20.
- test_reasoning_disable_recovery 9/1 (base green): lane 35, error_classifier must keep the fork's "does not offer" wording.
- test_usage_pricing 178/1 (base green): lane 28, `record_response_usage(turn_calls=)`.
- test_model_alias_entry_points 8/19 (base green): lanes 19 and 21, and the moved delegate tool, see FOLLOWUP.
- test_startup_model_arg_alias 12/1 (base green): lane 10, see FOLLOWUP.
- test_model_switch_custom_providers 74/1 error, test_user_providers_model_switch 16/1 error (base green): fixture
  `no_model_catalog_fetch` is in tests/conftest.py, lane 02.
- test_model_switch_overlay_provider_id 1/1 error at teardown (not on base): the provider registry refuses removal, lane 20 or the
  scaffold's auth stand-in; not settled.

Files all green, name without `test_` (passed): anon_picker 3, apply_model_switch_result_context 3, aux_picker_inventory 2,
bare_custom_picker_row 3, bedrock_model_picker 6, cli_model_switch_i18n 2, codex_catalog_extended_context 13,
codex_cli_model_picker 3, dashboard_model_switch_validation 1, direct_alias_reload 6, gateway_model_switch_cli 6,
invalid_context_length_warning 2, list_picker_providers 5, local_runtime_chat_picker_row 4, model_alias_credentials 65,
model_alias_save_relaunch 21, model_metadata_haiku5 24, model_metadata_local_ctx 41, model_picker_expensive_confirm 1,
model_picker_secret_scope 7, model_picker_usage 39, model_registry_codex_lane_window 74, model_registry_meta_view 27,
model_switch_cold_init 10, model_switch_configured_provider_routing 11, model_switch_confirm_thread 2,
model_switch_context_display 2, model_switch_endpoint_credentials 11, model_switch_external_process_alias 2,
model_switch_filter_unresolved 2, model_switch_inline_provider_syntax 6, model_switch_openai_api_mode 6,
model_switch_opencode_anthropic 4, model_switch_parsing 3, model_switch_persist_default 3, model_switch_provider_slash_form
21, model_switch_reasoning_flag 2, model_switch_reasoning_reresolve 2, model_switch_same_provider_credential 4,
model_switch_user_provider_slug_verbatim 2, model_switch_variant_tags 4, model_switch_vendor_credentials 5, model_validation
102, models_dev 104, nous_picker_cached_only_key 2, nous_picker_on_sale 11, nous_picker_pricing_cached_only 1,
parity_s3_model_meta_seams 11, picker_key_cmd_discovery 24, picker_prewarm 2, picker_probe_budget_decoupling 2,
resume_alias_model 1, resume_alias_remote_config 1, show_model_picker_exhausted_pool 2, token_memo_exact_key 1,
vertex_model_picker 4.

Also run, one file per process: test_anthropic_adapter 112, test_usage_pricing_vendor_fallback 15, test_probe_cache_followups 12,
test_registry_pins_parity_regressions 6: green. Red only on names missing from other lanes' files (session store, turn finalizer,
conversation loop, MoA client, gateway slash commands), all green on base: test_usage_unknown_contract 25/26,
test_usage_unknown_r6_findings 10/16, test_usage_unknown_fleetreview_repro 17/2, test_usage_unknown_consumers (does not import),
test_request_composition 38/4, test_cpa_lane_attribution 212/2 errors; test_context_estimator_multimodal 2/1 is lane 14, see FOLLOWUP.

Not run: test_usage_unknown_persisted_export and the other files that need the session store, cron or kanban writers.

## FOLLOWUP

- FOLLOWUP: hermes_cli/codex_models.py (lane 29), `_add_context_variants(model_ids, windows=None)`: as its first statement, `if codex_context_policy() == CODEX_CONTEXT_POLICY_LARGE: return list(model_ids)`, both names imported from agent.model_metadata in the function's own import; the rest stays upstream's. Tests: test_codex_context_policy::test_large_policy_picker_hides_legacy_900k_entries.
- FOLLOWUP: agent/auxiliary_client.py (lane 18), `_is_codex_gpt54_or_gpt55`: replace upstream's `bare.endswith(CODEX_CONTEXT_VARIANT_SUFFIX)` test with the fork's `from agent.model_metadata import codex_uses_large_window` / `if codex_uses_large_window(bare): return False`, and keep `gpt-6.2-sol` in the family tuple. Test: test_codex_context_policy::test_large_policy_no_272k_autoraise_or_banner_for_bare_eligible.
- FOLLOWUP: agent/chat_completion_helpers.py (lane 14): in `_image_part_chars` return `int(image_cost * COMPOSITION_CHARS_PER_TOKEN) + ...` (import from agent.model_metadata) instead of `image_cost * 4`; in `estimate_request_context_tokens` replace `// 4` by `_ceil_chars_to_tokens(...)` in the list, non-dict, `messages` and `input` returns (the last `values()` return stays `// 4` as in the fork). Test: tests/agent/test_context_estimator_multimodal.py.
- FOLLOWUP: tests/hermes_cli/test_gpt6_tiers_registration.py (lane 20), test_gpt6_tiers_share_the_codex_900k_contract_with_56: the fork's gpt-6 tiers are exact ids (no dated snapshot) with an 872,000 cap; take the fork's side of those two assertions.
- FOLLOWUP: hermes_cli/cli_init_mixin.py (lane 10), `_init_model_and_provider`: keep the fork's `resolve_startup_model_arg(...)` call (3307790714c3 lines 246-247). Test: test_startup_model_arg_alias::test_cli_init_wires_resolver_into_requested_provider.
- FOLLOWUP: cron/jobs.py (lane 19, 3307790714c3 line 3982) and hermes_cli/kanban_db.py (lane 21, line 3716): keep the fork's `resolve_model_pair_for_storage(model, provider)` call at write time. Test: tests/hermes_cli/test_model_alias_entry_points.py.
- FOLLOWUP: agent/subagents/config.py, `_resolve_delegation_credentials` (moved from tools/delegate_tool_config.py lines 550-552): keep the fork's `resolve_model_pair_for_storage` call at the new home; then in tests/hermes_cli/test_model_alias_entry_points.py lines 293, 320, 328 (no lane owns it) import that module instead of `tools.delegate_tool`.

Corrected against the parked version: the slot-name follow-up for agent/transports/codex.py is withdrawn. A slot name does not get
`reasoning.context` on the base either, so it is an older fork gap and not merge work.

## OPERATOR-DECISION

- OPERATOR-DECISION: a custom relay that lists an id ending in `-900k` literally now gets the bare id. The fork kept such an
  id unchanged (t_856b2f96 follow-up). Upstream needs the plain strip because its picker mints `-900k` for any slug. Taken:
  upstream. test_custom_responses_suffixed_listing_is_consistent is a strict xfail so the loss stays visible. To restore it,
  lane 18's transport must skip the strip when the route's own listing holds the suffixed id.
  This is NOT the fork's current behaviour, which the card asks for when a decision is open: the picker's minted ids make a
  strip limited to eligible ids unsafe in this lane's file. The parked block reason offered "keep literal -900k ids"; the
  release did not answer it, so the decision is still the operator's.
