# Lane 10 (agent models and providers) ledger, parity slice 1

Card t_5a4f267b. Conflict set reproduced with git 2.53.0; fingerprint 04ea59d0d611627a7ed71570d51f58837ef8efb4e7327e1d0cfd4b2b8a61e182 matched. 33 files resolved, 1 extra edit, nothing deleted.

OPERATOR-DECISION: thinking replay on direct Anthropic. Upstream now replays signed thinking from every earlier turn on models that keep it (Opus 4.5+, Sonnet 4.6+, Fable, Mythos); before, only the newest turn's was sent. I took that for direct api.anthropic.com and Nous Portal. Fleet relay lanes are unchanged: `preserve_thinking` and `preserve_thinking_window` still decide there, and `latest` is still the kill switch. That switch does not cover direct Anthropic, so the new policy there has no config switch. Two fork tests pin the old direct behaviour (first two FOLLOWUPs).

OPERATOR-DECISION: Sonnet 5.5 with reasoning off. Upstream sends `thinking: between_tools` and says `disabled` answers 400. The fork sends `disabled`, and a fork test freezes that. I took upstream's. I did not probe the API. Opus 5.6 and Sonnet 5.6 keep the fork's adaptive/low, which the fork measured.

agent/credential_pool_plugin.py and hermes_cli/auth_oauth_pkce_plugin.py resolve to the fork tip's exact content, so they are in the manifest but not in the commit diff.

## Files

| File | Choice | Why | Residual risk |
|---|---|---|---|
| agent/command_token_source.py | both | Upstream's closed stdin, fork's utf-8 encoding. | none |
| agent/bedrock_adapter.py | both | Union of the GPT-6 ids; the fork's gpt-6.1-terra added to upstream's context table. | The terra window (1,050,000) is copied from the default table, not read from a Bedrock page. |
| agent/codex_responses_adapter.py | both | Upstream's typed messages plus the fork's `developer` role. Conflict was the docstring. | none |
| agent/credential_pool.py | upstream | Upstream folded the Anthropic and plugin expiry checks into one call. It calls the fork's hardened helper. | none |
| agent/credential_pool_plugin.py | fork | The fork's `plugin_row_is_expiring` is a superset (per-provider skew, unreadable stamps). | none |
| agent/retry_utils.py | both | Independent additions. Lane 08 needs four of these names; all present. | none |
| agent/anthropic_adapter.py | upstream + fork | `between_tools` for Sonnet 5.5 added; the fork's unknown-newer rule and adaptive/low kept. | Second OPERATOR-DECISION |
| agent/anthropic_message_convert.py | upstream + fork | Upstream's route classifier and replay policy. A flagged relay is treated as native, and its window setting decides instead of the model. Marker hoist kept. | First OPERATOR-DECISION |
| agent/auxiliary_client.py | upstream + fork | Upstream's auth-type table, with the fork's kimi-oauth branch before it. Per-frame cancel check kept in `feed`, which now returns bool. | none found |
| agent/chat_completion_helpers.py | fork + upstream | See "Fallback switch" below. Runaway-stream cut added on both wires, fed the surrogate-repaired text. Confab notice, stop_details and bridge suffix kept. | The fallback swap stays inline, so later upstream edits to `bind_route_entry` do not reach it. |
| agent/codex_runtime.py | both | Upstream sends model, effort and tier on every turn. A persistent turn keeps the fork's own model and effort and selects no tier. | none found |
| agent/transports/codex_app_server_session.py | both | One `turn/start` builder. The session's current model and effort outrank the way back from a persistent turn. | none found |
| agent/transports/chat_completions.py | both | Fork's `effort_route` replaces the `is_kimi` / `is_tokenhub` flags. LM Studio moved to its profile, as upstream did. | A caller that passes LM Studio options without the profile now gets no effort field. |
| agent/reasoning_effort.py | both | `effort_display_label` has upstream's `api_mode` (lane 05 needs it) and the fork's custom-provider policy. | none |
| agent/model_metadata.py | both | Fork's registry rows and verified windows, capped by upstream's `catalog_max`. | The cap on registry rows is new behaviour from combining the two. |
| agent/usage_pricing.py | fork + upstream | Fork keeps explicit rows, so upstream's Bedrock Opus 5 and 5.5 rows are written that way. Added a Bedrock Fable 5.2 row, because the merged Bedrock catalog lists it. | Bedrock Fable 5.2 uses the direct Anthropic rate; no Bedrock price page was read. |
| providers/base.py | both | Both sides had added `hidden`; git kept two copies. One left, keyword-only as in the fork. | Upstream has it positional; bundled plugins pass it by keyword. |
| plugins/web/firecrawl/provider.py | both | Fork's search limit cap runs before upstream's keyless ring. | none |
| hermes_cli/auth_codex.py | both | Upstream's proxy cleanup and body cap; `httpx` still read through the auth facade for fork tests. | none |
| hermes_cli/auth_nous.py | both | `stale_access_token` and `pool_state` both passed. | none |
| hermes_cli/auth_oauth_pkce_plugin.py | fork | The fork already has upstream's `token_request`, inside a larger engine. | none |
| hermes_cli/inventory.py | both | Hidden providers, excluded aliases and usage/limit chips from upstream; picker prefs and snapshot reads from the fork. Fast and ultrafast both come from the fork's route resolver, now given the row's URL. | A row with no URL is judged by provider name only. |
| hermes_cli/model_switch_providers.py | both | `fast_custom_probe` and the snapshot `g` both passed. | none |
| hermes_cli/models.py | both | Provider list is filtered for hidden profiles and read from one snapshot. | none |
| hermes_cli/models_catalog_static.py | both | `listed_canonical_providers` takes an optional table, so snapshot readers stay on one generation. | none |
| hermes_cli/provider_catalog.py | both | Uses that argument. | none |
| tests/agent/test_anthropic_thinking_disable.py | union | | not run |
| tests/agent/test_model_metadata.py | union | | not run |
| tests/agent/test_usage_pricing.py | union | | not run |
| tests/agent/test_run_agent_codex_responses.py | union, less two | Upstream replaced two drain tests (see Names). | not run |
| tests/agent/transports/test_chat_completions.py | union | LM Studio tests use the profile, as upstream's do. | not run |
| tests/hermes_cli/test_inventory_pricing.py | fork | Duplicate `import pytest` removed. | not run |
| tests/hermes_cli/test_gpt6_tiers_registration.py | union | The gpt-6.1-sol clash is only apparent: both sides now allow `-900k` as an opt-in. Upstream's "bare slug keeps 272K" holds because tests/conftest.py pins the `advertised` policy. | not run |

Extra edit, agent/auxiliary_task_config.py: the fork's `single_attempt_config` check carried into upstream's moved `_get_auxiliary_task_config`.

### Fallback switch

Upstream moved the swap into `agent/route_binding.py`. Git merged that call in above the conflict, so taking either side alone would have been wrong. I kept the fork's inline swap: it checks the lane door between building the client and swapping, takes a rollback snapshot, and applies per-entry effort and tier. Upstream's new step (reset the Codex reasoning replay verdict) is added to it. `bind_route_entry` still serves voice turns and imports `_reresolve_fallback_reasoning_config` from here. The fork had deleted that function, so it is back, using the fork's rule: a per-model override applies, the global default never overwrites a live session effort.

## Registry features

Read in the resolved files; canary tests not run. Lines are in agent/chat_completion_helpers.py unless named.

- row 3 (chat pins, reply mismatch): the announce code this row shares is untouched, `_emit_fallback_announce` line 3026. The pin code itself is in gateway files.
- row 26 (announce once): dedupe on `_last_fallback_announced`, lines 3206 to 3215. Upstream's second notice line is still not adopted.
- row 27 (effort-only changes): `_old_reasoning_config` captured before the swap; labels at lines 3084 and 4427.
- row 28 (CLI usage caps are a quota): classification is in lane 08's files; no hunk here touched this file's part.
- row 29 (no plugin discovery at import): hermes_cli/models_catalog_static.py line 427, still no import-time sync. Lazy fill at hermes_cli/models.py line 215.
- row 30 (provider seam): snapshot reads at hermes_cli/models.py 1040 and 1260, hermes_cli/provider_catalog.py 78 and 79, hermes_cli/model_switch_providers.py 1276 and 1281, hermes_cli/inventory.py 754, 767 and 780.
- row 32 (wall budget): `note_lane_switch` line 4326, cut at 6463 to 6489.
- row 34 (budget cut evidence): lines 6476 and 6627 to 6631.
- row 40 (refusal stop_details): lines 5934, 5989 and 6039 to 6041.
- row 44 (one snapshot per picker listing): hermes_cli/model_switch_providers.py line 1281, passed on as `g=g`.
- row 49 (one cause per failover): `quota_seat_on_relay` line 3958 and the call to `_announce_fallback_switch`, unchanged.
- row 75 (tool argument key order): lines 4622 and 4623.

## Names not carried over

- `_keep_valid_latest_thinking`: renamed upstream to `_keep_valid_thinking`.
- `_parse_codex_final_response`, `_close_chunk_stream`, `_get_auxiliary_task_config` (agent/auxiliary_client.py) and `CuratedFallbackModels` (hermes_cli/models.py): moved upstream, still imported where used. `_read_main_api_key_if_same_host`: removed upstream, no caller left. The fork had changed only `_get_auxiliary_task_config`.
- `_buffer_fallback_notice`, `_AI_GATEWAY_HEADERS`, the body of `_contains_profile_reasoning_fields`, and the usage_pricing snapshot tables: already gone or replaced on the fork side.
- `_reresolve_fallback_reasoning_config`: restored, see above.
- `test_run_codex_stream_bounds_post_terminal_drain` and `test_run_codex_stream_drain_timeout_closes_raw_stream_when_managed_close_raises`: replaced upstream by four tests: `..._skips_post_terminal_drain_without_socket`, `..._owner_close_does_not_retry_raw_when_managed_close_raises`, `..._post_terminal_timeout_keeps_close_on_reader_thread`, `..._post_terminal_clean_drain_never_shutdowns`.
- `TestMoAContextLength.test_moa_custom_context_configures_compressor_threshold`: still in the file, in the fork's `TestAggregatorGreptileFixes` class.

## Checks

- Markers: 0 in all 34 files (all four tokens). Python: all 34 compile.
- Duplicate function, class and test names: one found (`ProviderProfile.hidden`), fixed.
- Imports between these 34 files and the whole staged tree: no missing name.
- pyflakes: no undefined names. It reports repeated `claude-sonnet-5` pricing keys and an `OpenAI` redefinition; both are on the fork tip already.
- No test file was run: their imports reach files that still had markers in the staged tree.
- Probe script, in a throwaway copy with other lanes' hunks set to the fork side and the removed org-skill names stubbed in agent/skill_utils.py:
  - 14 modules import, including chat_completion_helpers, auxiliary_client and codex_runtime.
  - Thinking replay: relay off sends none, relay `latest` the newest, relay `contiguous` all, direct Fable 5.1 all, direct Haiku 4.5 the newest.
  - Codex `turn/start`: normal, persistent, back to normal gives high, persistent, low, with the model restored.
  - Reasoning off, LM Studio and Kimi effort, Bedrock prices, single-attempt config and inventory fast flags gave the values described above.
- Not exercised: the runaway-stream cut, the fallback swap itself, and any live provider call.

## Follow-ups

FOLLOWUP: tests/agent/test_preserved_thinking_flag.py needs `test_direct_anthropic_unchanged_by_flag` (line 83) to expect `["sig-1", "sig-2"]`. The test pins the contract upstream replaced.
FOLLOWUP: tests/agent/test_thinking_cache_prefix_stability.py needs a new `_GOLDEN["direct"]` hash. The probe gave 7a389e8ccb0d950e05d72f1743bd65bf78302dba3b06690ecc1057be1151490d; recompute it on the assembled tree. The `flag-off` hash still matches.
FOLLOWUP: tests/agent/test_claude_opus_sonnet_5_6_rollout.py needs the `claude-sonnet-5-5` row of `BASE` changed: first value False, last value `{"thinking": {"type": "between_tools"}}`.
FOLLOWUP: agent/route_binding.py needs the fork's lane-door check and service-tier re-gate if voice turns should follow the same rules as fallback. Today only the inline fallback swap has them.
FOLLOWUP: hermes_cli/main_provider_setup.py line 906 could pass a `provider_seam` snapshot to `listed_canonical_providers()`. It works without it.
