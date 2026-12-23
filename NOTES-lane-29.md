# lane 29 WIP notes (t_46662315)

Plain commit on 3307790714c3. Not the final branch: final is parity/s3/lane-29, one commit, without this file.

## Files done (all 12 lane files resolved, no file left with conflicts)
agent/credential_pool.py is deleted; its fork delta lives in agent/credential_pool/{__init__,entries,pool,seeding}.py
and agent/credential_pool_selection.py. The other files of that package are upstream's (8868ca718caa) and arrive with the
merge, so this branch does not import on its own. Files in this commit:
- hermes_cli/auth.py
- hermes_cli/auth_oauth_grants.py
- hermes_cli/codex_models.py
- hermes_cli/auth_codex.py
- hermes_cli/auth_xai.py
- tests/hermes_cli/test_auth_codex_provider.py
- agent/credential_auth_recovery.py
- agent/credential_pool_plugin.py
- tests/agent/test_credential_pool_interrupt.py
- tests/agent/test_credential_pool_oauth_writethrough.py
- tests/hermes_cli/test_external_process_auth_status.py
- agent/credential_pool/__init__.py
- agent/credential_pool/entries.py
- agent/credential_pool/pool.py
- agent/credential_pool/seeding.py
- agent/credential_pool_selection.py
- tests/agent/test_credential_pool_adopt_rotated_entry.py

Edited outside `files` + lanes.json `extra_edits`, so list in lane-29.json extra_edits:
- agent/credential_pool/__init__.py (re-exports)
- tests/agent/test_credential_pool_adopt_rotated_entry.py (two doubles accept the new keywords)

## Left
1. Triage the red test files below (not triaged: mine, or another lane's scaffold side), then run the rest of the list.
2. ruff: tests/hermes_cli/test_auth_codex_provider.py:433 wants `from hermes_cli import auth`.
3. Write docs/sync/review/ledger-20261222-s3/lane-29.md and lane-29.json (resolved, deleted, extra_edits, followups).
4. Explain dropped fork names: _API_KEY_BASE_URL_RESOLVERS, _default_api_key_base_url, _provider_env_base_url,
   _ENV_BASE_URL_RESOLVERS, _singleton_predates_entry, _oauth_identity, _drop_undiscovered_astra. All are in the merge
   base and gone upstream. _resolved_key moved to hermes_cli/auth_store_paths.py.
   Upstream's test_save_codex_tokens_syncs_manual_device_code_entries is absent from the resolved test file.
5. Final single commit on 3307790714c3, push parity/s3/lane-29.

## Test setup used
Staged merge + scaffold.sh 29; uv sync --locked --extra all --extra anthropic --group dev --python 3.14.
Local-only shims, NOT in this commit: codex_uses_large_window and its policy names in agent/model_metadata.py (lane 36);
_swap_installed in agent/agent_runtime_helpers.py (lane 33); SwapOutcome in run_agent.py.
tests/agent/test_codex_owner_borrowed_row_exhaustion.py: 1 failed 1 passed, no model-route-changes.log written (cause not checked).

## Test results so far (last lines per file)
- tests_agent_test_anthropic_oauth_stress.py: 1 passed, 1 skipped in 1.76s rc=0
- tests_agent_test_codex_owner_refreshless_row.py: 12 passed in 3.76s rc=0
- tests_agent_test_codex_owner_review_receipts.py: 8 passed in 2.94s rc=0
- tests_agent_test_codex_owner_selection_review.py: 48 passed in 7.74s rc=0
- tests_agent_test_codex_owner_transaction.py: 20 passed in 5.57s rc=0
- tests_agent_test_credential_pool_anthropic_refresh_race.py: 2 passed in 1.66s rc=0
- tests_agent_test_credential_pool_anthropic_seed_freshness.py: 20 passed in 4.70s rc=0
- tests_agent_test_credential_pool_auto_detect.py: 1 passed in 5.06s rc=0
- tests_agent_test_credential_pool_bench_kinds.py: 31 passed in 23.19s rc=0
- tests_agent_test_credential_pool_codex_manual_refresh_race.py: 4 failed, 2 passed in 18.12s rc=1
- tests_agent_test_credential_pool_codex_rotation_targets.py: 2 failed, 5 passed in 12.94s rc=1
- tests_agent_test_credential_pool_codex_singleton_isolation.py: 2 passed in 1.54s rc=0
- tests_agent_test_credential_pool_connectors_guest.py: 1 passed in 1.74s rc=0
- tests_agent_test_credential_pool_disk_order.py: 2 failed, 12 passed in 25.21s rc=1
- tests_agent_test_credential_pool_error_redaction.py: 4 passed in 1.80s rc=0
- tests_agent_test_credential_pool_key_rotation.py: 2 passed in 1.40s rc=0
- tests_agent_test_credential_pool_lease_refresh_reselect.py: 2 passed in 1.29s rc=0
- tests_agent_test_credential_pool_logins.py: 2 passed, 1 warning, 2 errors in 3.15s rc=1
- tests_agent_test_credential_pool_no_entries_log_throttle.py: 3 passed in 1.59s rc=0
- tests_agent_test_credential_pool_nous_refresh_stampede.py: 3 passed in 5.16s rc=0
- tests_agent_test_credential_pool_nous_transient_401.py: 2 failed, 4 passed in 6.67s rc=1
- tests_agent_test_credential_pool_oat_authtype.py: 2 passed in 1.45s rc=0
- tests_agent_test_credential_pool_oauth_401_recovery.py: 10 failed, 35 passed in 12.66s rc=1
- tests_agent_test_credential_pool_oauth_writethrough.py: 1 failed, 4 passed in 2.38s rc=1
- tests_agent_test_credential_pool_opaque_key_redaction.py: 2 passed in 1.51s rc=0
- tests_agent_test_credential_pool_operations.py: 7 passed in 2.59s rc=0
- tests_agent_test_credential_pool_plugin_seam.py: 6 passed in 2.12s rc=0
- tests_agent_test_credential_pool_profile_oauth_fork.py: 45 passed in 17.60s rc=0
- tests_agent_test_credential_pool_provider_boundary.py: 9 passed in 2.13s rc=0
- tests_agent_test_credential_pool.py: 60 passed in 11.16s rc=0
- tests_agent_test_credential_pool_refresh_sweep_spacing.py: 1 passed in 2.49s rc=0
- tests_agent_test_credential_pool_routing.py: 1 failed, 11 passed in 9.10s rc=1
- tests_agent_test_credential_pool_seed_existing_env_sources.py: 5 passed in 2.86s rc=0
- tests_agent_test_credential_pool_seed_freshness.py: 41 passed in 8.64s rc=0
- tests_agent_test_credential_pool_selection_previous_release.py: 1 passed in 1.31s rc=0
- tests_agent_test_credential_pool_singleton_freshness.py: 2 failed, 28 passed in 9.07s rc=1
- tests_agent_test_credential_pool_sole_cooldown.py: 9 passed in 2.90s rc=0
- tests_agent_test_credential_pool_sole_rotate_recovery.py: 1 passed in 1.42s rc=0
- tests_agent_test_credential_pool_terminal_refresh_visibility.py: 1 failed, 8 passed in 2.36s rc=1
- tests_agent_test_credential_pool_unmatched_rotation_bound.py: 1 passed in 1.46s rc=0

## Error lines of the red files
- tests_agent_test_credential_pool_codex_manual_refresh_race.py
    FAILED tests/agent/test_credential_pool_codex_manual_refresh_race.py::test_a_failed_save_does_not_make_the_sync_replay_the_spent_token
    FAILED tests/agent/test_credential_pool_codex_manual_refresh_race.py::test_a_deferred_refresh_never_deadlocks_a_pool_lock_holder_waiting_for_the_store[none]
    FAILED tests/agent/test_credential_pool_codex_manual_refresh_race.py::test_a_deferred_refresh_never_deadlocks_a_pool_lock_holder_waiting_for_the_store[disk_full]
    FAILED tests/agent/test_credential_pool_codex_manual_refresh_race.py::test_a_deferred_refresh_never_deadlocks_a_pool_lock_holder_waiting_for_the_store[peer_rotates]
          1 E           OSError: [Errno 28] No space left on device
- tests_agent_test_credential_pool_codex_rotation_targets.py
    FAILED tests/agent/test_credential_pool_codex_rotation_targets.py::test_unmatched_401_rotation_refreshes_an_expired_codex_token
    FAILED tests/agent/test_credential_pool_codex_rotation_targets.py::test_concurrent_429_rotations_onto_one_expired_login_neither_stall_nor_time_out
          1 E       AssertionError: assert (PooledCredential(provider='openai-codex', id='codex-0', label='codex-0', auth_type='oauth', priority=0, source='manual... agent_key=None, agent_key_expires_at=None, request_count=1
- tests_agent_test_credential_pool_disk_order.py
    FAILED tests/agent/test_credential_pool_disk_order.py::test_contended_refresh_save_keeps_operator_reorder[owned]
    FAILED tests/agent/test_credential_pool_disk_order.py::test_contended_refresh_save_keeps_operator_reorder[borrowed-root]
- tests_agent_test_credential_pool_logins.py
    ERROR tests/agent/test_credential_pool_logins.py::test_a_signed_out_login_leaves_rotation_until_it_is_reinstated
    ERROR tests/agent/test_credential_pool_logins.py::test_registered_transports_use_the_native_client_and_environment_resolver
          2 E       TypeError: additive container: provider registry entries cannot be removed or reordered
- tests_agent_test_credential_pool_nous_transient_401.py
    FAILED tests/agent/test_credential_pool_nous_transient_401.py::test_forced_refresh_never_adopts_the_bearer_that_just_failed
    FAILED tests/agent/test_credential_pool_nous_transient_401.py::test_a_401_retries_at_once_with_a_key_a_peer_rotated_into_the_store
          1 E       AssertionError: the retry must use the key the store holds now
          1 E       AssertionError: expected exactly one real refresh POST, got []
- tests_agent_test_credential_pool_oauth_401_recovery.py
    FAILED tests/agent/test_credential_pool_oauth_401_recovery.py::test_a_capped_refresh_never_reaches_the_post_on_any_provider_branch[openai-codex-device_code]
    FAILED tests/agent/test_credential_pool_oauth_401_recovery.py::test_a_capped_codex_401_mentioning_a_usage_limit_never_lets_the_quota_probe_post
    FAILED tests/agent/test_credential_pool_oauth_401_recovery.py::test_a_codex_401_for_the_current_token_still_refreshes_unless_capped[True]
    FAILED tests/agent/test_credential_pool_oauth_401_recovery.py::test_a_codex_401_for_the_current_token_still_refreshes_unless_capped[False]
    FAILED tests/agent/test_credential_pool_oauth_401_recovery.py::test_a_peers_dead_or_benched_verdict_on_an_unchanged_row_is_not_adopted[dead]
    FAILED tests/agent/test_credential_pool_oauth_401_recovery.py::test_a_peers_dead_or_benched_verdict_on_an_unchanged_row_is_not_adopted[exhausted]
    FAILED tests/agent/test_credential_pool_oauth_401_recovery.py::test_a_sibling_row_marked_dead_or_benched_is_not_adopted[dead]
    FAILED tests/agent/test_credential_pool_oauth_401_recovery.py::test_a_sibling_row_marked_dead_or_benched_is_not_adopted[exhausted]
    FAILED tests/agent/test_credential_pool_oauth_401_recovery.py::test_a_spent_but_uncommitted_rotation_is_not_adopted
    FAILED tests/agent/test_credential_pool_oauth_401_recovery.py::test_a_sibling_rotated_bearer_with_an_unreadable_expiry_is_not_adopted
          2 E       AssertionError: the peer-marked bearer was handed back
          2 E       AssertionError: assert [] == ['claude-3-rt-0']
          1 E       AssertionError: an in-memory bearer of unknown expiry was adopted
          1 E       AssertionError: a spent pair was handed back or POSTed
- tests_agent_test_credential_pool_oauth_writethrough.py
    FAILED tests/agent/test_credential_pool_oauth_writethrough.py::test_codex_pool_refresh_holds_auth_store_lock_across_post
          1 E       AttributeError: module 'agent.credential_pool.pool' has no attribute 'load_pool'
- tests_agent_test_credential_pool_routing.py
    FAILED tests/agent/test_credential_pool_routing.py::TestGatewayTurnRoutePool::test_resolve_turn_includes_pool
          1 E   ImportError: cannot import name 'provider_routing_agent_kwargs' from 'gateway.run_config_loaders' (/Volumes/fleet-scratch/workspaces/default/t_46662315/repo/gateway/run_config_loaders.py)
- tests_agent_test_credential_pool_singleton_freshness.py
    FAILED tests/agent/test_credential_pool_singleton_freshness.py::test_nous_forced_refresh_does_not_spend_stale_refresh_token[2026-07-22T15:28:55Z-2026-07-22T15:28:55Z-synthetic-pool-refresh]
    FAILED tests/agent/test_credential_pool_singleton_freshness.py::test_nous_forced_refresh_does_not_spend_stale_refresh_token[2026-07-22T15:28:55Z-2026-09-10T05:00:00Z-synthetic-store-refresh]
          2 E           TypeError: _write_shared_nous_state() missing 1 required keyword-only argument: 'renewal'
- tests_agent_test_credential_pool_terminal_refresh_visibility.py
    FAILED tests/agent/test_credential_pool_terminal_refresh_visibility.py::test_terminal_manual_codex_refresh_quarantines_same_refresh_token_alias
          1 E       KeyError: 'tokens'
