# Lane 29 (credpool-auth), card t_46662315

Base 3307790714c3, theirs 8868ca718caa. The staged merge fingerprint matched (cfc9b604f4d8). The fork had added 12 names to
`agent/credential_pool.py` and changed 25; they now live in upstream's package `agent/credential_pool/`. The branch does
not import on its own: `logins.py` and `providers.py` of that package arrive with the merge.

## Files

- agent/credential_pool.py: deleted (upstream b2e75613a65 split it). The fork behaviour is re-applied in the package, listed below. Risk: upstream rewrote the refresh and rotation flow, so the fork's rules run at different points of it.
- agent/credential_pool/pool.py (extra): upstream plus the Codex owner gates, rotated-key adoption, the relay quota rule, the Nous freshness groups, kimi-oauth refresh and the Anthropic commit stamp. Risk: the largest hand port of the lane.
- agent/credential_pool/seeding.py (extra): upstream plus the singleton freshness gate, the kimi singleton, and `load_pool` sending Codex to its owner. Risk: low.
- agent/credential_pool/entries.py (extra): upstream plus the relay quota predicate, the kimi expiry helper and one account-id parser. Risk: low.
- agent/credential_pool/__init__.py (extra): re-exports the fork names that tests and `agent/codex_owner.py` import. Risk: none known.
- agent/credential_pool_selection.py (extra): upstream plus owner re-checks after deferred refreshes, the owned variant of the cooling-grant renewal, and adoption in `_rotate_unmatched`. Risk: the owned renewal holds the pool lock across a POST, as the fork's owner transaction already does.
- agent/credential_auth_recovery.py: upstream's file, with every swap going through the fork's `_swap_installed`, so a keyless swap is not counted as recovered. Risk: needs lane 33 (FOLLOWUP).
- agent/credential_pool_plugin.py: upstream; only comments differ. Risk: none.
- hermes_cli/auth.py: upstream plus kimi-oauth, `get_codex_account_id`, `_auth_lock_path`, and the provider seam under upstream's per-home registry. Risk: low.
- hermes_cli/auth_codex.py: upstream plus owner routing in `resolve_codex_runtime_credentials`, manual rows never joined to the singleton, `http_status` on refresh errors, the probe slot reservation, and expired refresh-less rows skipped. Risk: the owner's error text (FOLLOWUP lane 50).
- hermes_cli/auth_oauth_grants.py: upstream byte for byte. The one name that goes is `_oauth_identity`, which upstream removed because nothing calls it. Risk: none known.
- hermes_cli/auth_xai.py: upstream plus the role-mirror access-only slots, write-back of a root grant to root, and clearing a stale login error on save. Risk: low.
- hermes_cli/codex_models.py: upstream plus the fork's curated rows (gpt-6.1-sol, gpt-6.2-sol, gpt-6.1-terra) and hidden -900k rows under the large policy. Upstream's account-discovery filter removed gpt-6.2-sol from the offline list; it now applies to config.toml and cache hints only, not to the curated list. Risk: an account without GPT-6.2 sees that row offline, as on the fork today.
- tests/agent/test_credential_pool_interrupt.py: upstream deleted it. Kept as the fork has it: both cases are fork-changed or fork-added. It equals the base, so the commit's diff does not show it.
- tests/agent/test_credential_pool_oauth_writethrough.py: both sides kept. The fork's Codex lock test calls the package's `load_pool`.
- tests/hermes_cli/test_auth_codex_provider.py: both sides kept. In place of upstream's alias-sync test stands the fork's opposite rule, test_save_codex_tokens_preserves_manual_rows_even_with_identical_tokens (fork #673). Upstream's "a throttled singleton refresh does not use the pool" is rewritten to the fork's rule and renamed. One double moved from `load_pool` to the token endpoint.
- tests/hermes_cli/test_external_process_auth_status.py: both sides kept. Registry writes go through `keep_generation`.

Test files outside my list. No lane owns them; all are in `extra_edits`:

- tests/_fixtures/pooled_state_reset.py: upstream's reset popped rows from the registries. It now restores a seam generation without them.
- tests/agent/test_credential_pool_logins.py, tests/hermes_cli/test_auth_oauth_pkce_plugin.py, tests/hermes_cli/test_codex_leftover_vendor_base_url.py: teardown restores the seam generation.
- tests/agent/test_credential_pool_oauth_401_recovery.py: Codex pools are loaded from a store, because the fork refuses a Codex refresh without an owner.
- tests/agent/test_credential_pool_codex_rotation_targets.py: dropped the assertion that the pool lock is free during a Codex POST (OPERATOR-DECISION 1).
- tests/agent/test_credential_pool_codex_manual_refresh_race.py, tests/agent/test_credential_pool_disk_order.py: the early-save cases now drive xAI, which still uses that code. A Codex refresh does not. In the peer case a forced xAI refresh adopts the saved pair, so one POST is expected instead of two.
- tests/agent/test_credential_pool_terminal_refresh_visibility.py: the owner store drops an emptied `tokens` mapping, and the test accepts that.
- tests/agent/test_credential_pool_nous_transient_401.py: the fixture stamps `obtained_at`.
- tests/agent/test_credential_pool_singleton_freshness.py: passes upstream's new required argument `renewal`.
- tests/agent/test_credential_pool_adopt_rotated_entry.py: two doubles accept the new keywords.
- tests/agent/test_relay_lane_quota_state.py: passes upstream's two new arguments.
- tests/hermes_cli/test_auth_codex_quota_probe.py: the probe double is set on both modules.
- tests/hermes_cli/test_auth_codex_self_heal.py: recovery starts from an expired access-only login, because the fork serves a valid one.

## Fork behaviours carried, and the test that names each

I named the guards by reading them. I did not revert each behaviour to watch its test fail. Results are in the test table.

- Codex rows belong to one auth store and refresh in its transaction: tests/agent/test_codex_owner_transaction.py, test_codex_owner_selection_review.py, test_codex_owner_review_receipts.py.
- A row that another process rotated is adopted, not refreshed or benched: tests/agent/test_credential_pool_adopt_rotated_entry.py. One change: adoption also passes upstream's checks now, so a DEAD, benched or spent row is not handed back. For Anthropic, xAI, Nous and plugin rows a forced refresh leaves this to upstream's re-read under the store lock.
- An older singleton pair never displaces a newer row (`_SINGLETON_FRESHNESS_GROUPS`, `_drop_stale_singleton_token_material`, the Nous pair and key clocks, `pool_state`): tests/agent/test_credential_pool_seed_freshness.py, test_credential_pool_anthropic_seed_freshness.py, test_credential_pool_singleton_freshness.py.
- Seat quota on a relay lane is never stored on the row (`relay_lane_quota_is_relays`): tests/agent/test_relay_lane_quota_state.py.
- kimi-oauth login, refresh and seeding: tests/hermes_cli/test_auth_kimi_oauth_provider.py.
- xAI role-mirror slots: tests/hermes_cli/test_xai_oauth_mirror_access_only.py.
- Expired refresh-less Codex rows are not handed out: tests/agent/test_codex_owner_refreshless_row.py.
- One parser for the ChatGPT account id: tests/hermes_cli/test_codex_account_id.py.
- Manual Codex rows stay independent of the singleton: tests/hermes_cli/test_auth_codex_provider.py.
- Hidden -900k rows under the large policy: tests/agent/test_codex_context_policy.py names the policy. I did not run it.

NO-GUARD: `_save_xai_oauth_tokens` clears `last_auth_error` after a good save (fork #326). I did not confirm a test for it.
NO-GUARD: gpt-6.2-sol in the offline list is covered only by the general check in test_codex_catalog_never_offers_chatgpt_rejected_pro_slugs.

## Names that are gone, and why

- `_API_KEY_BASE_URL_RESOLVERS`, `_ENV_BASE_URL_RESOLVERS`: upstream ff9cd76eb32 moved endpoint routing into provider profiles.
- `_default_api_key_base_url`, `_provider_env_base_url`: last touched by upstream cafda7bf382, which uses declared provider credentials.
- `_resolved_key`: now in hermes_cli/auth_store_paths.py; auth.py imports it.
- `_oauth_identity`: upstream 5a583fb3338, no caller.
- `_drop_undiscovered_astra`: upstream 1a831506822; `codex_model_requires_account_discovery` does this now.
- `_singleton_predates_entry`: now `singleton_predates_entry`.
- The other rows of `moved_functions` keep their names, in the package or in credential_pool_selection.py.

I searched every Python file of the staged tree for `from <my module> import <name>` and for patch targets on my modules. No name is missing.

## Registry features

Row 30 (provider-registry generation seam): kept. `PROVIDER_REGISTRY` is `_SeamProviderRegistry`: upstream's per-home reads
over the fork's `GuardedDict`. `insert_after` adds a row in one swap. tests/hermes_cli/test_provider_auth_seam.py passed.
Not run: tests/fork_canaries/test_fork_canary_provider_seam.py and tests/test_provider_registry_seam.py. They need lane 20's
containers. No path of row 30 moved.

## OPERATOR-DECISION

- OPERATOR-DECISION: a Codex refresh holds the pool lock across its POST (the fork's owner transaction, agent/codex_owner.py). Upstream releases the lock there, so other sessions do not wait on a slow token endpoint. I kept the fork's behaviour. Moving the owner transaction to upstream's lock order is a separate change.
- OPERATOR-DECISION: after a throttled (429) singleton refresh the fork moves on to a healthy pool row; upstream reports the throttle. I kept the fork's behaviour.

## FOLLOWUP

- FOLLOWUP: agent/agent_runtime_helpers.py (lane 33): keep the fork's _swap_installed(agent, entry). agent/credential_auth_recovery.py imports it; without it every 401/403 recovery raises ImportError.
- FOLLOWUP: agent/agent_runtime_helpers.py (lane 33): in _recover_rate_limit keep the fork's relay rule (t_d780729d): when relay_lane_quota_is_relays(pool.provider, current_entry.last_error_code, current_entry.failure_reason) is true, set current_last_status to None before the pre-exhausted branch. Import it from agent.credential_pool. Red until then: tests/agent/test_relay_lane_quota_state.py::test_pre_exhausted_relay_row_does_not_skip_same_route_retry.
- FOLLOWUP: run_agent.py (lane 33): keep class SwapOutcome; _swap_installed and tests/agent/test_credential_pool_interrupt.py use it.
- FOLLOWUP: agent/model_metadata.py (lane 36): keep codex_uses_large_window, codex_context_policy, _codex_context_policy_from_config and the CODEX_CONTEXT_POLICY_* names. hermes_cli/codex_models.py and agent/codex_tier_notice.py use them, and hermes_cli.runtime_provider and gateway.run do not import without them. Also keep _extract_chatgpt_account_id and the kimi membership context lengths.
- FOLLOWUP: agent/anthropic_adapter.py (lane 36): keep _kimi_oauth_token_provider_for and the swap of a stored kimi-oauth JWT for the bearer hook; tests/hermes_cli/test_auth_kimi_oauth_provider.py is red until then.
- FOLLOWUP: agent/usage_pricing.py (lane 36): keep _infer_vendor_from_model and the kimi membership prices (same test file).
- FOLLOWUP: agent/auxiliary_client.py (lane 18): keep the kimi-oauth branch of the auxiliary resolver (same test file).
- FOLLOWUP: agent/codex_headers.py (lane 18): read the account id through hermes_cli.auth.get_codex_account_id; tests/hermes_cli/test_codex_account_id.py::test_codex_account_id_parser_is_single_sourced allows one parser.
- FOLLOWUP: agent/codex_owner.py (lane 50): apply docs/sync/review/ledger-20261222-s3/lane-29-codex_owner.patch: when the quota probe does not restore a cooling row, resolve_runtime reports the probe's verdict (sign in again after a 401) or the quota wall with retry_after, instead of a bare 'in cooldown'. With the patch test_auth_codex_quota_probe.py, test_auth_codex_self_heal.py and four test_codex_owner_*.py files passed (127). Without it ten cases of test_auth_codex_quota_probe.py are red.
- FOLLOWUP: hermes_cli/config.py (lane 03): get_env_value_prefer_dotenv must keep the fork's revoked-dotenv rule (t_8dccb8ef, C3 #1217): a value whose .env line was removed is not served from the scope. The pool now reads every env credential through this function; it no longer has its own copy of the rule. Lane 03's wip branch already has it. Guard: tests/hermes_cli/test_dotenv_key_revocation.py.
- FOLLOWUP: tests/conftest.py (lane 02): keep the fork's autouse fixture _pin_codex_context_policy_advertised and its marker real_codex_context_policy. Without it four cases of tests/hermes_cli/test_codex_models.py are red, because the default policy hides the -900k rows.
- FOLLOWUP: gateway/run_config_loaders.py (lane 32): keep provider_routing_agent_kwargs; without it gateway.run does not import.
- FOLLOWUP: agent/message_sanitization.py (lane 31): keep _splice_surrogates, _SurrogateSplicer and their helpers; agent/relay_llm.py imports _splice_surrogates.
- FOLLOWUP: hermes_cli/models_catalog_static.py (lane 20): CANONICAL_PROVIDERS must be a provider_seam container again: provider_catalog() raises AttributeError in the staged tree. Two or three cases of tests/hermes_cli/test_auth_oauth_pkce_plugin.py need it.
- FOLLOWUP: test files that pop, clear or setitem a provider registry (assembler): registry row 30 makes the registries additive, so .pop/.clear and monkeypatch.setitem fail at teardown with 'additive container'. Use tests/provider_generation.keep_generation(monkeypatch), or provider_seam.snapshot() and _restore(). These files match a search; I did not run or edit them: tests/agent/subagents/test_delegation_provider_selection.py, tests/agent/test_gpt62_astra_call_sites.py, tests/agent/test_init_fallback_on_client_error.py, tests/gateway/test_session_oauth_override.py, tests/hermes_cli/test_external_process_override_fallback.py, tests/hermes_cli/test_external_process_picker_auth.py, tests/hermes_cli/test_inventory.py, tests/hermes_cli/test_models_relay_base_url.py, tests/hermes_cli/test_model_switch_overlay_provider_id.py, tests/hermes_cli/test_model_validation.py, tests/hermes_cli/test_oauth_core_seams.py, tests/hermes_cli/test_plugin_host_mixed_profiles.py, tests/hermes_cli/test_sdk_lifecycle.py, tests/hermes_cli/test_web_oauth_cli_login.py, tests/hermes_cli/test_web_oauth_pkce_router.py, tests/providers/test_missing_credentials_hints.py, tests/providers/test_provider_plugin_concurrent_scan.py, tests/providers/test_provider_plugin_update.py, tests/providers/test_registry_home_scope.py, tests/providers/test_runtime_base_url_hook.py.

## Tests

Host msa2-2: staged merge plus `scaffold.sh 29`, sandboxed HOME, HERMES_HOME unset, through the test gate. Files ran in
batches, not one per call, because the host was saturated and a gated call waited minutes. Local shims stood in for other
lanes' missing names. None is in this commit: codex_uses_large_window (36), _swap_installed and SwapOutcome (33),
_splice_surrogates (31), the policy fixture (02). Two autouse fixtures of tests/hermes_cli/conftest.py were off, because
hermes_cli.kanban_db lacks `_worker_processes` and `_worker_identities` (lane 21).

| Batch | Result |
|---|---|
| tests/agent: every test_credential_pool*.py, every test_codex_owner*.py except multiprocess. tests/hermes_cli: test_auth_codex_provider, test_auth_codex_self_heal, test_external_process_auth_status, test_provider_auth_seam, test_codex_models | 2 failed, 575 passed, 2 skipped, 1 error in 40.04s |
| test_auth_oauth_pkce_plugin, test_codex_leftover_vendor_base_url, test_external_process_auth_status, after the teardown fix | 3 failed, 46 passed, 2 skipped in 4.16s |
| test_auth_codex_quota_probe, test_auth_codex_self_heal, four test_codex_owner files, WITH the lane 50 patch | 127 passed in 6.48s |
| First pass, before the last fixes: test_auth_codex_provider, test_auth_kimi_oauth_provider, test_auth_xai_oauth_provider, test_xai_oauth_mirror_access_only, test_codex_models, test_auth_nous_provider, test_external_process_auth_status, test_codex_account_id, test_provider_auth_seam, test_auth_commands, test_auth_codex_quota_probe, test_auth_codex_self_heal | 47 failed, 301 passed, 3 skipped, 1 error in 24.33s |
| Second pass, 12 files: test_relay_lane_quota_state, test_auth_codex_bounded_body, test_auth_codex_browser_login, test_auth_codex_no_proxy_ipv6, test_auth_key_prefix_skip, test_auth_lock_timeout_diagnosis, test_auth_loopback_preconnect, test_auth_model_key_env, test_auth_oauth_pkce_plugin, test_auth_placeholder_rejection, test_auth_pool_operations, test_auth_profile_fallback | 4 failed, 200 passed, 1 skipped, 4 errors in 18.24s |
| Third pass, 12 files: test_auth_provider_gate, test_auth_provider_scope, test_auth_qwen_provider, test_auth_registry_home_scope, test_auth_registry_profile_rows, test_auth_store_read_failure, test_auth_store_windows_encoding, test_auth_store_windows_share_hold, test_auth_toctou_file_modes, test_auth_xai_grok_proxy, test_auth_xai_http_credentials, test_auth_xai_url_policy | 61 passed, 2 skipped in 6.47s |
| Fourth pass, 12 files: test_authenticated_providers_exhausted_pool, test_codex_catalog_quota_cooldown, test_codex_cli_model_picker, test_codex_credential_host_binding, test_codex_device_login_ssl_hint, test_codex_device_login_transient_retry, test_codex_foreign_provider_prefix, test_codex_leftover_vendor_base_url, test_codex_relogin_copy_names_profile, test_codex_runtime_plugin_migration, test_codex_runtime_switch, test_codex_token_writethrough | 2 failed, 163 passed, 1 error in 15.43s |

test_external_process_auth_status was edited after the first batch (its one error there) and ran again in the second.

Reds left, with their class:

- test_codex_owner_borrowed_row_exhaustion.py, 1 case: state/model-route-changes.log is not written. The fork's writer is in agent/chat_completion_helpers.py (BLOCKED-BY lane 14).
- test_credential_pool_routing.py, 1 case: provider_routing_agent_kwargs (BLOCKED-BY lane 32).
- test_auth_codex_quota_probe.py, 10 cases: BLOCKED-BY lane 50, green with the patch.
- test_relay_lane_quota_state.py, 1 case: BLOCKED-BY lane 33.
- test_auth_kimi_oauth_provider.py, 22 cases: names of anthropic_adapter, usage_pricing, model_metadata and auxiliary_client (BLOCKED-BY lanes 36 and 18).
- test_codex_account_id.py, 5 cases: BLOCKED-BY lanes 36 and 18.
- test_auth_oauth_pkce_plugin.py, 3 cases: BLOCKED-BY lanes 20 and 32.
- test_codex_foreign_provider_prefix.py, 2 cases: `_normalize_model_for_provider` of the classic CLI no longer raises for an unknown provider prefix. Not traced further (hermes_cli/cli_model_switch_mixin.py, lane 10).
- test_aux_runtime_follows_credential_swap.py 1, test_codex_xai_oauth_recovery.py 2, test_compression_fallen_back_live_credential.py 2: `_splice_surrogates` (BLOCKED-BY lane 31). They ran before that shim and were not run again.

Base check: test_codex_models.py, test_codex_account_id.py and test_relay_lane_quota_state.py pass on 3307790714c3 (175 passed).
Not run: test_codex_owner_multiprocess.py and the remaining test files that only mention my modules (operator ruling of 01:20 PST).
Also passed, one file per call: tests/agent/prompt_cache_lifecycle/test_warmer_credential_refresh.py, and in tests/agent
test_anthropic_borrowed_row_authority, test_anthropic_credential_ownership, test_anthropic_credential_persist_failure,
test_anthropic_oauth_expiry_refresh, test_anthropic_oauth_stress, test_auxiliary_client_cache_follows_credential,
test_auxiliary_client_custom_credential_order, test_auxiliary_client_minimax_oauth, test_codex_usage_attribution.

## Checks before the push

- Conflict markers, all four tokens, in the resolved files: 0.
- `py_compile` of all 31 files: ok. lane-29.json parses.
- Function-name comparison against both sides: only the names above are missing. Test names replaced: test_save_codex_tokens_syncs_manual_device_code_entries, test_transient_singleton_refresh_failure_does_not_use_pool. Removed by upstream: test_surviving_manual_entry_is_marked_dead_after_terminal_refresh and the helper `_exhausted_pool_store`.
- Duplicate function or test names inside a file: none.
- ruff: 17 findings, 16 in test_credential_pool_singleton_freshness.py and one unused noqa in test_relay_lane_quota_state.py, on fork lines this lane did not write.
