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

## Tests

msa2-3, Python 3.14, staged merge with the scaffold, through test-gate. The scaffold was extended with stand-ins for lanes
02, 20, 21, 29, 32, 35 (fork names grafted onto upstream's file), so this is evidence for this lane's files only.

- The lane's 9 test files, 8 changed test files, the new file and related model tests: 1324 passed, 24 failed, 2 errors,
  1 xfailed. One of the 24 (haiku-5 stale cache row) was this lane's fault and is fixed; a rerun of the six metadata files
  gave 289 passed, 1 failed (blocked, below). The whole set was not run again after that fix.
- The other 23 failures and 2 errors, by reading each trace:
  - BLOCKED-BY lane 20 (models.py, inventory.py, providers/, runtime provider): registered_profile_name_and_alias,
    desktop_surfaces, gpt62_support x4, limits catalog body cap x3, prompt-cache rulings x2, overlay provider id error.
  - BLOCKED-BY lane 28: gemini_bridge_argon_blackbox. Lane 41: static_tier x2. Lane 35: does_not_offer_level.
  - BLOCKED-BY lane 18: no_272k_autoraise x3, slot_answers_like_its_target x3. Lane 29: the two picker `-900k` tests.
  - fixture `no_model_catalog_fetch` missing: tests/hermes_cli/conftest.py was on upstream's side.
- Slot tests that build an agent, cron and kanban writers, usage-unknown exports: not provable here, other lanes' files.

## FOLLOWUP

- FOLLOWUP: hermes_cli/codex_models.py (lane 29) needs the fork's policy filter: no `-900k` entries offered under `large`.
- FOLLOWUP: agent/auxiliary_client.py (lane 18) needs `codex_uses_large_window` in `_is_codex_gpt54_or_gpt55`.
- FOLLOWUP: agent/transports/codex.py (lane 18) needs a slot name resolved before the persistent-reasoning `context` check.
- FOLLOWUP: agent/chat_completion_helpers.py (lane 14) needs the fork's 3.5 chars-per-token divisor
  (test_context_estimator_multimodal).
- FOLLOWUP: tests/hermes_cli/test_gpt6_tiers_registration.py (lane 20) asserts upstream's 900K and dated gpt-6 snapshots; the
  fork's values are 872K and exact ids.

## OPERATOR-DECISION

- OPERATOR-DECISION: a custom relay that lists an id ending in `-900k` literally now gets the bare id. The fork kept such an
  id unchanged (t_856b2f96 follow-up). Upstream needs the plain strip because its picker mints `-900k` for any slug. Taken:
  upstream. test_custom_responses_suffixed_listing_is_consistent is a strict xfail so the loss stays visible. To restore it,
  lane 18's transport must skip the strip when the route's own listing holds the suffixed id.
