# Slice 3, lane 08 (store-front), card t_f43b8ee8

Base 3307790714c3, theirs 8868ca718caa. Conflict fingerprint matched the brief (cfc9b604f4d8, 847 unmerged files).
The commit is not buildable alone: it needs lanes 07, 23, 44 (store), 21 (kanban), 06 (delegation mirror).
The assembler reads `lane-08.json`; a path not listed there was not changed.

## The ten lane files

| File | Choice | Why, residual risk |
|---|---|---|
| hermes_state.py | upstream's stand-in, plus `_FORK_FORWARDED` (names) and `_FORK_METHODS` (30 `store.fork` verbs on `SessionDB`) | R3-1 lets fork callers import from here in this slice. Risk: a caller that uses another old method gets an AttributeError naming it. A scan of all product files found none left except the lockowners.py line below; it covers module names, not method calls on a passed object. |
| hermes_state_schema.py | deleted | Fork change carried to persistence/sqlite/_schema.py: the usage-unknown columns and their latch in the table rebuild, the trigram config gate (`_ensure_trigram_fts_schema`). Column DDL is lane 07's `_schema_ddl.py`. |
| hermes_state_fts.py | deleted | Fork change carried to `_schema.py`. |
| hermes_cli/gateway_session_store.py | upstream's structure, fork undo core kept | |
| persistence/sqlite/admin/_schema_history.py | both; the fork's column events keep their place, upstream's come after | |
| tests/hermes_cli/test_browse_schema_drift.py | both sides | 15 names missing against ours are all upstream's own removals. |
| tests/hermes_cli/test_session_system_prompt_dedup.py | upstream's | The two fork cases moved to tests/persistence_sqlite/conversation/test_system_prompt_storage.py. |
| tests/hermes_state/test_live_db_isolation_guard.py | deleted | Fork change is in tests/persistence_sqlite/core/test_live_db_isolation_guard.py. |
| tests/persistence_sqlite/core/test_deployed_root_container_shape.py | fork's, repointed | |
| tests/persistence_sqlite/core/test_production_root_anchor.py | fork's, repointed | |

## Extra edits: product files

| File | What |
|---|---|
| persistence/sqlite/_holder.py | upstream's holder plus the fork's: checkpoint connection off the writer lock, retry of the cross-thread SystemError, `timings=`, `patience_s=`, kanban-worker patience cap, live-writer registry hooks, lock-holder ledger, autocheckpoint off, `compare_and_set_meta`, `get_meta_committed`, finalizer handling |
| persistence/sqlite/_schema.py | see above. Found on the way: upstream's stale-index recovery rebuilt the trigram index although the config turns it off; fixed and tested |
| persistence/sqlite/_state/guard.py | the account-home anchor and the deployed root; the test-context predicate stays in `hermes_test_context.py` and is re-exported (that is why four upstream names look missing) |
| persistence/sqlite/_backend.py | one line, `fork`. Carries lane 06's `delegation_mirror` line too (told on t_dd7fefd8); both lanes list the file, the union is what is here |
| persistence_assembly.py | nobody's file: the handle forwards `fork` |
| persistence/core/errors.py | `RewindWouldOrphanError`, `TranscriptInvariantError` |
| hermes_state_ext.py | trigram and session-list config gates |
| hermes_test_context.py | nobody's file: takes upstream's new rule that `run_tests_parallel.py` is a test runner. The merge had put that rule in guard.py only, where the fork no longer defines the predicate |
| scripts/ci/check_backend_imports.py | nobody's file: `hermes_state_ext` and `hermes_state_roots` are pure helpers, not the stand-in |
| new: persistence/sqlite/{_last_active,fork}.py, conversation/_store/{fork_undo,fork_reads,skew,resume_markers,session_list_denorm}.py, gateway/_route_validation.py | homes of the fork-only `SessionDB` methods |

## Moved functions

- `_ensure_test_isolation`, the three `_*_PATIENCE_S`, `_open_writer_conn`, `_execute_write`, `_halt_db_corrupt`, `_try_wal_checkpoint`, `__init__`, `close`, `__del__`, `_TOKEN_DELTA_ROUTE_FIELDS`: persistence/sqlite/_holder.py, `StoreHolder`.
- `_default_db_path`: kept on the stand-in (kanban-home-cards imports it).
- `_IMPORT_DEFAULT_DB_PATH`: dropped; upstream has no import-time default path any more.
- `_SESSION_MODEL_USAGE_HEAL_DDL`, `_heal_session_model_usage_pk`, `_init_schema`, `_run_data_migrations`, `_migrate_v22_session_model_usage`, `_init_fts`, `_is_trigram_unavailable_error`, `_enter_fts_fail_open`: persistence/sqlite/_schema.py, free functions with `holder` first.

Fork-added names, base to ours: 64 in hermes_state.py, 2 in hermes_state_schema.py, 0 in hermes_state_fts.py. All carried under the same name except:
- `_clone_message_tail_rows`: dead in ours (no product caller). Upstream's `_clone_message_rows` does the work; lane 23's copy ends with the recency recompute.
- `_sqlite_supports_trigram`: dead in ours. `_drop_trigram_triggers`: now inside `_ensure_trigram_fts_schema`.
- `session_counts_by_source`: no product caller; upstream's `sessions.count_by_source` gives the same histogram (tested).

## Registry features

- Row 55 (periodic PASSIVE checkpoint on its own connection, off the store lock): survived in `StoreHolder._try_wal_checkpoint`, `_kick_wal_checkpoint`, `_checkpoint_conn_locked`. Upstream's two additions are in as well: the bounded wait for the lock and the WAL header check. Test: `test_the_periodic_checkpoint_does_not_hold_the_writer_lock`.
- Row 68 (reply before the post-turn hooks; no stale goal continuation): my files hold only its store half, `compare_and_set_meta` and `get_meta_committed`. Test: `test_compare_and_set_meta_creates_once_and_swaps_on_a_match`. The order of reply and hooks is in the gateway lanes; I did not check it.

## Fork behaviour and the test that fails without it

F = tests/persistence_sqlite/conversation_store/test_fork_store_verbs.py

| Behaviour | Test |
|---|---|
| trigram index off by config, also after a stale-index rebuild | F `test_trigram_config_*` (5), `test_trigram_fts_config_enabled_fail_open` |
| title, channel and platform search | F, 10 `search_sessions_by_title` cases |
| effective_last_active: import, backfill, audit, backfill on open | F `test_import_recomputes_*`, `test_backfill_and_audit_*`, `test_an_old_store_is_backfilled_on_open` |
| restore_ids, redo count, orphan-tool refusal | F `test_restore_ids_*`, `test_a_rewind_that_would_orphan_*`; tests/test_undo_redo_stack.py |
| interrupt-close lookup, skew histories, desktop resume breaker | F, one case each |
| cross-thread SystemError is retried; writer connection only under its lock | F `test_a_cross_thread_*`; tests/state/test_writer_conn_thread_safety.py (I planted an unlocked read and it went red) |
| kanban-worker patience cap, 30 s transcript patience, write timings | F, one case each |
| usage-unknown flags survive the table rebuild | F `test_a_rebuilt_usage_table_*` |
| live-writer registry | tests/persistence_sqlite/core/test_dbfile_live_writer_registry.py |
| live state.db and live blackbox store refused from a test | test_live_db_isolation_guard, test_deployed_root_*, test_production_root_anchor, tests/plugins/blackbox/test_live_store_guard.py |

NO-GUARD: `_route_validation.py` has no test of its own in this lane; tests/gateway/test_routing_save_contention.py covers it once lane 44's route saves and tests/conftest.py are assembled. Not run green here.
NO-GUARD: `session_list_denorm.py` is covered by lane 44's test_session_list_denorm_acceptance.py and _reland.py, which that lane still has to repoint.
NO-GUARD: `sweep_desktop_auto_resume_state` and `get_last_turn_usage` have no store-level test here.

## Two fixes to fork code, found by upstream's tests

- `_resolve_effective_last_active_root` was one recursive join. With stale planner statistics SQLite read all of `sessions` at each lineage step while the writer was held (upstream's test_detached_result_lineage_index.py went red). It is now one primary-key lookup per step, as in upstream's `_compression_lineage`, and it ends on a parent cycle. The downward walks have their join order pinned. Test: F `test_the_recency_root_walk_*` and that upstream file, which I changed only to accept `SCAN chain` (a CTE reading its own rows).
- tests/persistence_sqlite/core/test_fts_layout.py: one case patches `_ensure_trigram_fts_schema`, the function lane 07's `_maintenance.py` now calls.

## Old test files

- tests/test_hermes_state_{core,maintenance,messages,search}.py deleted (579 cases). Upstream split and rewrote this suite under tests/persistence_sqlite when it removed the old store. I compared names and fork edits, not every body: 337 of the names have no same-named case upstream. The fork-added cases are in F. Fork-changed cases differ mostly by `include_timestamp=True` on `get_messages_as_conversation`, an argument lane 23 keeps; there is no fork case for that default in this lane.
- NO-GUARD: `test_message_rendered_content_is_append_only_source_contract` is not carried. It scanned the text of hermes_state.py; the message SQL is now in lane 23's messages_sql.py.
- tests/test_restore_ids.py deleted: carried to F and tests/test_undo_redo_stack.py.
- tests/test_hermes_state_dbfile_live_writer_registry.py and test_hermes_state_del_finalizing.py moved to tests/persistence_sqlite/core/.
- tests/state/test_writer_conn_thread_safety.py: the three hammering cases are dropped here, upstream's file of the same name in tests/persistence_sqlite/core has them. The lock sweep and the retry cases stay.

## Follow-ups

FOLLOWUP: persistence/sqlite/_state/lockowners.py needs, in `_write_record` (line 234), `from persistence.sqlite._state.holders import describe_holder_pid` in place of `from hermes_state_holders import ...` (module is gone; the error is swallowed, so the lock-holder ledger stops silently). Lane 50's extra edit.
FOLLOWUP: gateway/session_persistence.py line 760 (lane 34's branch at the time) calls `self._seed_chat_model_pins(entries)`; only `SessionStore._seed_chat_model_pins_locked(self)` exists, in gateway/session.py and in ours. Lane 34 has to settle the name and the argument.
FOLLOWUP: agent/session_persistence.py (lane 33) needs the fork's `write_user_row_content` (agent/turn_context.py and agent/route_identity.py use it), `recompute_last_active=True` on the turn's batch append, and the skip of superseded rows. Without them test_hermes_state_standin.py (2) and test_session_list_denorm_reland.py (3) are red.
FOLLOWUP: tests/agent/test_redact_served_replies_logs.py line 295 and tests/discord/test_restart_backfill_steered_message.py line 139 import the removed hermes_state_messages; new home persistence/sqlite/conversation/_store/messages.py (functions take `holder` first). No lane lists them.
FOLLOWUP: scripts/ci/state_db_access_allowlist.tsv needs the fork files that open or query a state.db themselves (about 30: the LCM plugin, the kanban modules, a few gateway files and scripts). Run `python scripts/ci/check_backend_imports.py` on the assembled tree and list what it prints. Nobody's file; the list depends on the other lanes, so I left it.

No OPERATOR-DECISION.

## Checks

```
MISSING-vs-ours hermes_state.py 137 AsyncSessionDB AsyncSessionDB.__getattr__ AsyncSessionDB.__init__ RewindWouldOrphanError SessionDB SessionDB.__del__ SessionDB.__enter__ SessionDB.__exit__ SessionDB.__init__ SessionDB._active_duplicate_tool_result_ids SessionDB._assert_unique_gateway_route_rows SessionDB._assert_unique_gateway_routes ...
MISSING-vs-ours hermes_cli/gateway_session_store.py 1 SurfaceLabelReader.__getattr__
MISSING-vs-theirs persistence/sqlite/_state/guard.py 4 _has_pytest_ancestor _in_test_context _process_looks_like_pytest _running_under_pytest
MISSING-vs-ours tests/hermes_cli/test_browse_schema_drift.py 15 _SlowProgress _SlowProgress.__getattr__ _SlowProgress.__init__ _SlowProgress.close _SlowProgress.set_progress_handler test_boot_refuses_at_once_when_another_home_has_a_real_owner test_budget_refusal_on_unowned_store_names_repair_not_a_gateway test_every_raw_schema_catch_up_handles_an_old_indexed_column test_gateway_boot_never_waits_on_a_slow_integrity_scan test_integrity_scan_runs_before_the_lock_is_taken test_legacy_gateway_holding_the_store_without_a_lock_is_not_written test_owned_refusal_names_the_owning_multiplexers_restart test_read_only_lagging_store_gets_a_permissions_message test_slow_integrity_scan_is_bounded_and_not_repeated_on_every_poll test_unopenable_lock_on_lagging_store_is_a_named_503
MISSING-vs-ours tests/hermes_cli/test_gateway_session_store.py 2 test_run_budget_flag_rides_session_create test_verbose_flag_rides_session_create
MISSING-vs-ours tests/hermes_cli/test_session_system_prompt_dedup.py 14 _prompt_count db test_compact_rows_omit_hash_and_never_read_prompt_blob test_compression_child_continues_the_parents_tool_pin test_compression_child_uses_content_addressed_prompt test_deleting_one_shared_session_preserves_prompt_until_final_reference test_every_session_deletion_path_reclaims_final_prompt_reference test_existing_session_enrichment_does_not_leak_unused_prompt test_explicit_prompt_clear_records_writer_stack test_imported_prompts_are_deduplicated test_prompt_snapshots_are_deduplicated_and_hydrated_for_readers test_route_changes_keep_the_prompt_and_replacement_collects_orphans test_route_updates_keep_prompt_until_replacement_is_ready test_v24_inline_prompts_migrate_once_to_content_addressed_storage
MISSING-vs-ours tests/test_state_db_recover_hint_pasteable.py 1 test_every_sqlite3_recover_remedy_in_hermes_state_is_escaped
MISSING-vs-theirs tests/persistence_sqlite/core/test_writer_conn_thread_safety.py 1 TestSystemErrorTransactionBoundary.test_matching_error_inside_callback_is_not_replayed
MISSING-vs-ours tests/state/test_writer_conn_thread_safety.py 6 TestConcurrentReadersDoNotRaceTheWriter TestConcurrentReadersDoNotRaceTheWriter._run_race TestConcurrentReadersDoNotRaceTheWriter.test_activity_label_noop_fast_path_race_free TestConcurrentReadersDoNotRaceTheWriter.test_compression_lock_holder_reads_race_free TestConcurrentReadersDoNotRaceTheWriter.test_pending_handoff_reads_race_free TestConcurrentReadersDoNotRaceTheWriter.test_unlocked_writer_conn_use_is_enumerated
files 44 marker lines 0 all compile
```

No DUP line: no function or test name is defined twice in a file. The missing names are explained above; for the tests they are upstream's own removals, except the two moved prompt cases, the renamed `..._in_the_repair_module_is_escaped` and the three hammering cases.
upstream's `test_matching_error_inside_callback_is_not_replayed` is replaced by the fork's `..._is_replayed_then_propagates`: the fork retries that error on purpose (2026-08-20 incident).

## Tests

Run in a scratch tree: the staged merge, plus the lane branches as they were pushed about 01:20 to 01:50 PST, one file at a time through the test gate on msa2-2. 156 files have a result: 150 green, 6 with a red. The host was full, so the last sweep of the store folder covered part of it; an earlier sweep of all 591 store and contract files ran before my last edits. No whole-tree run.

| File | Result |
|---|---|
| tests/agent/test_refuseless_pricing.py | 17 passed |
| tests/gateway/test_stop_marker_slow_write_attribution.py | 7 failed, 1 warning |
| tests/hermes_cli/test_browse_schema_drift.py | 20 passed, 1 warning |
| tests/hermes_cli/test_cli_hint.py | 135 passed |
| tests/hermes_cli/test_gateway_session_store.py | 61 passed, 1 warning |
| tests/hermes_cli/test_managed_scope_test_context.py | 1 failed, 8 passed |
| tests/hermes_cli/test_session_system_prompt_dedup.py | 1 passed |
| tests/hermes_cli/test_sqlite_util_canonical.py | 11 passed, 1 warning |
| tests/persistence_sqlite/conversation/test_detached_result_lineage_index.py | 8 passed |
| tests/persistence_sqlite/conversation/test_system_prompt_storage.py | 12 passed |
| tests/persistence_sqlite/conversation_store/test_fork_store_verbs.py | 40 passed, 1 warning |
| tests/persistence_sqlite/core/test_dbfile_live_writer_registry.py | 8 passed |
| tests/persistence_sqlite/core/test_del_finalizing.py | 5 passed |
| tests/persistence_sqlite/core/test_deployed_root_container_shape.py | 14 passed, 1 warning |
| tests/persistence_sqlite/core/test_fts_index_fail_open.py | 6 passed, 1 warning |
| tests/persistence_sqlite/core/test_fts_layout.py | 23 passed |
| tests/persistence_sqlite/core/test_live_db_isolation_guard.py | 7 passed, 1 warning |
| tests/persistence_sqlite/core/test_production_root_anchor.py | 8 passed, 1 warning |
| tests/persistence_sqlite/core/test_writer_conn_thread_safety.py | 5 passed |
| tests/persistence_sqlite/core/test_zeroed_state_db.py | 8 passed |
| tests/plugins/blackbox/test_live_store_guard.py | 12 passed, 1 warning |
| tests/state/test_writer_conn_thread_safety.py | 4 passed |
| tests/test_state_db_recover_hint_pasteable.py | 7 passed |
| tests/test_undo_redo_stack.py | 18 passed, 1 warning |

Reds left:

| File | Result | Class |
|---|---|---|
| tests/gateway/test_stop_marker_slow_write_attribution.py | 7 failed, 1 warning | BLOCKED-BY lane 34 (`_seed_chat_model_pins`, 6) and the gateway stop lanes (`snapshot_stop_targets`, 1). I repointed the store half; it has not been green, so check my port when it runs |
| tests/hermes_cli/test_managed_scope_test_context.py | 1 failed, 8 passed | environment: the test needs a process with no pytest ancestor and the test gate wrapper is one; the same case was red with the merge's unedited hermes_test_context.py |
| tests/persistence_sqlite/core/test_session_list_denorm_reland.py | 3 failed, 22 passed, 1 skipped, 1 warning | BLOCKED-BY lane 33 (agent flush) |
| tests/persistence_sqlite/core/test_state_db_repair_live_writer_guard.py | 1 failed, 11 passed | BLOCKED-BY lane 02 (conftest fixture; lane 07 wrote the FOLLOWUP) |
| tests/scripts/test_check_backend_imports.py | 1 failed, 69 passed | the allowlist FOLLOWUP |
| tests/test_hermes_state_standin.py | 2 failed, 37 passed, 1 warning | BLOCKED-BY lane 33 (`write_user_row_content`) |

Other green files of the store folder:

test_accounting_queue, test_admin_opens_tracked, test_archive_compact_lock_scope, test_backup_opens_tracked, test_backup_parity, test_checkpoint_conn_macos_barrier, test_clean_close_residual_poison, test_compact_columns_folder, test_compacted_tool_paints_once, test_compaction_carried_tail, test_conftest_wal_gate, test_corrupt_stored_instant, test_cross_vm_fs_wal_refusal, test_data_migration_contention, test_dedupe_migration_contention, test_deleted_wal_checkpoint_guard, test_deleted_wal_generation_guard, test_detached_result_precheck, test_discard_unadmitted, test_doctor_parity, test_doctor_write_health_errors, test_exclusive_title_precedence_parity, test_float_content_text, test_fork_usage_and_prompt_fields, test_fts_cjk_index_retirement, test_fts_cjk_retirement_concurrency, test_fts_fresh_bootstrap_admission, test_fts_holder_instance_scope, test_fts_index_rebuild, test_fts_layout_drift, test_fts_optimize_progress, test_fts_orphan_shadow_repair, test_fts_projection_integrity, test_fts_rank_corruption_scope, test_fts_rebuild_admission, test_fts_rebuild_corruption_class, test_fts_runtime_rebuild, test_fts_tool_write_bounds, test_fts_trigram_cron_exclusion, test_fts_trigram_subagent_exclusion, test_fts_update_of_narrowing, test_hidden_session_counts, test_holder_compression_replay, test_holder_context_manager, test_holder_leak_sweep, test_holder_lifecycle, test_holder_lock_bounds, test_holder_open_close, test_holder_read_conn_pool, test_holder_read_path_split, test_holder_symlink_fail_closed, test_interrupt_close_session_lookup, test_isolation_marker_env, test_latest_local_tie, test_latest_todo_undone_copy, test_legacy_refusal_repair, test_lineage_latest_page_cost, test_lineage_marker_shapes, test_listing_cells, test_listing_page_first, test_listing_search_order, test_live_db_guard_ancestry, test_local_identity_pin, test_local_lineage_cache, test_local_prefix, test_local_recency, test_lockguard_fcntl_tolerance, test_maintenance_parity, test_message_reference_reads, test_model_config_corrupt_rows, test_network_fs_wal_warn, test_no_locked_readers_gate, test_preview_head_cut, test_profile_repair_parity, test_publication_refusal_order, test_raw_schema_catch_up, test_read_pool_exhaustion_warning, test_read_pool_stats, test_read_pool_wait_and_tracking, test_recency_precision, test_reconcile_parity, test_recovery_parity, test_refusals, test_registry_lifecycle, test_repair_integrity_check_lease, test_repair_unavailable_health, test_reply_visibility, test_resolve_resume_session_id, test_restore_alternation_repair, test_restore_holder_scan, test_restored_row_reinsert_guard, test_resume_prefix_one_read, test_resume_skips_subagent_rows, test_resume_summary_carrier_once, test_retired_wal_generation_capture, test_rewind_surfaces_invariant, test_rotated_tool_stub_paints_once, test_routing_write_isolation, test_runtime_schema, test_safe_copy_logger, test_schema_folder, test_schema_init, test_schema_parity, test_schema_read_probe, test_search, test_search_admission, test_search_admission_waits, test_search_context_batch, test_search_during_rebuild, test_search_or_relaxed_fallback, test_session_archiving, test_session_delete_profile_isolation, test_session_git_metadata_generation, test_session_hidden, test_session_id_recognition_recovery, test_session_lifecycle_status, test_session_list_denorm_acceptance, test_session_list_index_choice, test_session_marker_roundtrip, test_shared_holder_registry, test_sqlite_lock_safe_inspection, test_state_db_holders, test_state_db_holders_windows_live, test_state_db_lock_fail_closed, test_state_db_malformed_repair, test_state_db_notadb_fail_closed, test_state_db_repair_loop_cap, test_writer_mutex_patience
