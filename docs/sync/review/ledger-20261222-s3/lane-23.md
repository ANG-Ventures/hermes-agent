# Lane 23 (store-messages), card t_6ec47c3a

Base 3307790714c3, upstream 8868ca718caa; staged-merge fingerprint cfc9b604... matched. Upstream's `persistence/` layout is the
base of every file; the fork's changes were put back into it function by function (R3-1). The commit is not buildable alone.

"M" below is `persistence/sqlite/conversation/_store/messages.py`. "Contract" tests run on SQLite and on the reference backend.

## Files

| File | Choice | Residual risk |
|---|---|---|
| hermes_state_messages.py | deleted; moved to M, `_store/messages_sql.py`, `session_rules/fork_markers.py` | none known |
| hermes_state_mutations.py | deleted; moved to `persistence/authority/runtime.py` (parsing) and `persistence/sqlite/authority/_mutation.py` (apply) | none known |
| hermes_state_api_content.py | deleted; moved to `_store/api_content.py` | none |
| hermes_state_coverage.py | deleted; the one fork change is dropped, see OPERATOR-DECISION 1 | see there |
| hermes_state_detached_results.py | deleted; moved to `_store/detached_results.py` | needs FOLLOWUP 2 for its query plan |
| persistence/sqlite/conversation/_store/mutation_transcript.py | upstream's text plus `require_user_role` and `restore_in_transaction` | none |
| tests/gateway/test_undo_rewind_session.py | the fork's half-turn contract on upstream's store fixtures; upstream's `test_rewind_pins_raw_active_ids_when_projection_hides_review_harness` is the fork's `test_rewind_operates_on_raw_active_rows_not_projection` | the two compare-and-set cases stay xfail, as on the fork |
| tests/persistence_sqlite/conversation_store/test_append_messages_batch.py | union | none |
| tests/hermes_state/test_rewind_surfaces_invariant.py | deleted; upstream's tests/persistence_sqlite/conversation/test_rewind_surfaces_invariant.py replaces it. The fork's only change (gateway and CLI count half turns) is held by tests/gateway/test_undo_rewind_session.py::test_rewind_n_turns and tests/cli/test_undo_redo_half_turn.py | the three surfaces are no longer compared in one test |
| tests/persistence_sqlite/core/test_archive_compact_lock_scope.py | new folder accepted, repointed to persistence | none |
| tests/persistence_sqlite/core/test_archive_retires_routing.py | new folder accepted, all 15 cases repointed to the storage interface; the idle-sweep case calls `maintenance.auto_archive_lineage` | none |

Extra edits: `persistence/conversation/messages.py` (Protocol and records), `persistence/sqlite/conversation/messages.py` (repository),
`_store/rewind.py` (`rewound_ids`), `_store/tool_preview.py` and `_store/transcript_paging.py` (oversized prompt on display reads),
`tests/contracts/_reference/` (five files, the same verbs), `session_rules/fork_markers.py` (new: the store may not import `agent`),
`tests/contracts/authority/test_mutation_commands_contract.py`, `tests/contracts/conversation/test_fork_message_verbs_contract.py` (new),
`tests/persistence_sqlite/conversation/test_detached_result_lineage_index.py` (allows the scan of the recursive CTE `ancestors`, which is
not a table), `tests/state/test_archive_compact_tool_result_invariant.py` (repointed), and the two broken importers tests/agent/test_redact_served_replies_logs.py and
tests/discord/test_restart_backfill_steered_message.py.

## Moved functions (every manifest row) and the test that fails without each

- `set_message_api_content(display_metadata_patch)`: `_store/api_content.py`. contract test_fork_message_verbs::test_metadata_patches_land_with_the_write_they_ride_on
- `_resolve_carried_row_ids`: dropped, OPERATOR-DECISION 1.
- `_append_detached_result` (recency bump): `_store/detached_results.py`. NO-GUARD 1.
- `_message_row_params` (masks served secrets): M. tests/agent/test_redact_served_replies_logs.py::test_every_store_writer_masks_assistant_rows
- `append_message`, `_insert_message_rows`, `_clone_message_rows`, `clear_messages`, `replace_messages_in_transaction` (recency): M. lane 08's test_fork_store_verbs.py and lane 44's test_session_list_denorm_* files
- `append_messages_batch`, `_append_messages_in_transaction` (`row_ids_out`, `recompute_last_active`): M. conversation_store/test_append_messages_batch.py
- `_carry_parent_timestamps` (donate before the originals are archived): upstream's `_carry_uid_timestamps` already runs before the archive in both writers. Nothing to carry.
- `_archive_named_rows`, `archive_and_compact`, `_archive_and_compact_on_conn`, `_reconcile_display_orders` (hash before the write lock): M. core/test_archive_compact_lock_scope.py. Duplicate tool-result refusal: tests/state/test_archive_compact_tool_result_invariant.py (repointed, 6 passed).
- `set_user_message_content` (`display_metadata_patch`, `clear_api_content`): M. contract test_metadata_patches_land_with_the_write_they_ride_on
- `resolve_active_row_id`: M, query shared as `ACTIVE_CLONES_SQL`. No behaviour change.
- `_row_to_message_dict`, `get_messages` (`preserve_unparseable_tool_calls`): M, and `TranscriptRead`. NO-GUARD 2.
- `_display_messages_from_conn` (oversized prompt restored): M. contract test_an_oversized_prompt_is_restored_on_display_reads_only covers the paged display read
- `get_messages_as_conversation`, `_rows_to_conversation` (`include_timestamp`, unanswered voice note left out of replay): M. contract test_a_flagged_row_does_not_count_as_a_delivered_platform_message
- `_dedupe_replayed_user` (key from the row's timestamp): upstream's `ReplayUserIndex` keys on the message's timestamp, which is now always present there, because it is removed last. Nothing to carry.
- `rewind_to_message` (`require_user_role`, `rewound_ids`, orphan guard): M. contract test_a_half_turn_rewind_and_its_restore_round_trip and test_a_half_turn_cut_that_would_orphan_a_tool_result_is_retryable
- `has_platform_message_id(unless_flag)`: M. contract test_a_flagged_row_does_not_count_as_a_delivered_platform_message
- `validate_action`: `parse_mutation` in `persistence/authority/runtime.py` (`half_turn`, `restore`). contract test_parse_mutation_*
- `apply_action`, `_rewind`, `_restore`: `_mutation.py`. contract test_a_half_turn_* and test_a_restore_is_all_or_none_*
- Added names: every fork-only name exists again. `active_user_row_by_message_uid`, `user_message_contains`, `get_messages_by_ids`, `active_user_row_ids_flagged` and `has_steered_platform_message_id` each have a case in the contract file.

New in this merge, not on the fork: a caller's live message now stays unmasked, because the interface copies it before the write. A
compaction therefore masks the caller's copies before it compares them with the rows. Without that a masked reply reads as rewritten
and its old copy stays beside the carried one. Test: test_compaction_recognises_a_masked_row_from_the_callers_unmasked_copy (fails with the fix reverted).

`restore` needs `expected_generation`, in both `_GENERATION_REQUIRED` and `_mutation.py` (lane 44's request).

## Registry features

- Row 55 (passive WAL checkpoint on its own connection): no code of it is in my files; it lives in lane 08's `_holder.py`. Guard: test_fork_store_verbs.py::test_the_periodic_checkpoint_does_not_hold_the_writer_lock.
- Row 68 (reply before post-turn hooks): no code of it is in my files; gateway lanes. Its test file was not run here.

## OPERATOR-DECISION

1. OPERATOR-DECISION: the fork let a held message with no row id and no timestamp match a stored row by unique text. Upstream's new code matches by `message_uid` and says never to search by text. The fork needed it only because its loader left the timestamp out by default. The loader now includes it by default, so I did not carry the text match. This holds once FOLLOWUP 1 is applied. Remaining case: a row stored before uids existed, loaded with `include_timestamp=False`; its old copy then stays as compacted history.
2. OPERATOR-DECISION: `include_timestamp` on `get_messages_as_conversation` now defaults to True (fork: False). Upstream's readers all expect the timestamp, and most fork callers already passed True.

## FOLLOWUP

1. FOLLOWUP: persistence/sqlite/workers/_compression.py (lane 44): `payload.get('include_timestamp', False)` becomes `payload.get('include_timestamp', True)`. agent/runtime_session_compression.py (lane 44) `get_messages_as_conversation`: default `include_timestamp=True`, and send the key only when it is False. Red until then: contracts/workers/test_worker_compression_reads_contract.py (1) and workers/test_runtime_worker_history.py (1).
2. FOLLOWUP: persistence/sqlite/_last_active.py (lane 08) `_resolve_effective_last_active_root`: write the two joins as `CROSS JOIN sessions child INDEXED BY sqlite_autoindex_sessions_1 ON child.id = ancestors.id` and `CROSS JOIN sessions parent INDEXED BY sqlite_autoindex_sessions_1 ON parent.id = child.parent_session_id`. Without it a store with stale statistics scans the whole sessions table on message writes that bump recency, inside the write transaction. Measured: conversation/test_detached_result_lineage_index.py is 4 failed without it, 8 passed with it.
3. FOLLOWUP: agent/message_metadata.py (lane 31): re-export `OVERSIZED_USER_PROMPT` and `UNANSWERED_VOICE_NOTE_KEY` from `session_rules.fork_markers`, so each has one definition.
4. FOLLOWUP: tests/persistence_sqlite/core/test_runtime_restore_mutation.py (lane 44): imports the deleted `hermes_state_runtime`; repoint it.
5. FOLLOWUP: tests/test_undo_redo_stack.py (no lane): calls `db.replace_messages` and reads `get_session()['redo_count']`; the stand-in `SessionDB` (lane 08) has neither. Repoint both to the store functions.

## NO-GUARD

1. NO-GUARD: the recency bump of a detached result.
2. NO-GUARD: `preserve_unparseable_tool_calls` at the new location. The reference backend stores decoded calls, so the flag has no effect there.


## Tests

Host msa2-4, test gate, one file at a time, sandboxed HOME, HERMES_HOME unset. The tree was the scaffold plus my files, plus lane 08's
wip (ea42d5b8618) and lane 44's wip (56febd088fc), plus local stand-ins for lane 07 (`_schema_ddl.py`, `_state/dbfile.py`,
`sqlite_support.py`), because lane 07 had pushed nothing. FOLLOWUP 2 was applied in that tree. These results do not cover the assembled tree.

482 files green (6585 cases passed): all other files of tests/contracts and of tests/persistence_sqlite/ conversation, conversation_store,
authority, coordination, core and workers. After the last edit to messages.py
(`include_timestamp` on `_rows_to_conversation`) I ran the contract conversation and authority folders and all of tests/persistence_sqlite
listed above. The other contract folders (core, gateway, housekeeping, workers) ran before it; of those only
test_worker_compression_reads_contract.py ran again.

Red, 39 files. None is attributed to this lane's files:

| File | Result | Class |
|---|---|---|
| tests/agent/test_redact_served_replies_logs.py | 6 failed, 17 passed, 1 warning | 5 cases need `_splice_surrogates` (agent/message_sanitization.py), the `redact_served_in_replies_and_logs` default (config_defaults) and the log record ids; the sixth passes once lane 34's gateway/session_context.py is in (run). The store cases pass |
| tests/contracts/conversation/test_sessions_contract.py | 1 failed, 240 passed, 1 skipped | lane 44: archive now ends the session; reference backend not updated |
| tests/contracts/gateway/test_routing.py | 1 failed, 82 passed | lane 44, same archive change |
| tests/contracts/housekeeping/test_maintenance_contract.py | 2 failed, 56 passed | lanes 44 and 07: the idle sweep's archive |
| tests/contracts/housekeeping/test_session_retention.py | 1 failed, 36 passed | lanes 44 and 07: the idle sweep's archive |
| tests/contracts/workers/test_worker_compression_reads_contract.py | 1 failed, 17 passed | FOLLOWUP 1 |
| tests/discord/test_restart_backfill_steered_message.py | 5 failed | gateway/run_config_loaders.py lacks `provider_routing_agent_kwargs`; not graded |
| tests/gateway/test_undo_rewind_session.py | 2 xfailed, 4 errors | tests/conftest.py lacks the fork's TEST_PLACEMENT_ROOT_RECEIPT; not graded |
| tests/persistence_sqlite/conversation_store/test_auto_archived_lineage_reactivation.py | 3 failed, 3 passed | lanes 44 and 07: `auto_archived` is not stamped |
| tests/persistence_sqlite/conversation_store/test_cron_run_sessions.py | 1 error | gateway/run_config_loaders.py, as above |
| tests/persistence_sqlite/conversation_store/test_fork_store_verbs.py | 4 failed, 33 passed | lane 08's own test file at ea42d5b8618, a work in progress |
| tests/persistence_sqlite/conversation_store/test_repaired_history_commit_coverage.py | 7 failed | gateway/run_config_loaders.py, as above |
| tests/persistence_sqlite/coordination/test_compression_busy_retry.py | 1 error | another lane's file (07, 08, 44 or kanban), first error: `>>>>>>> 8868ca718caa2783317e0ea144fcdfdc73bb93f5:tests/persistence_sqlite/coordination/test_compression_busy_retry.py` |
| tests/persistence_sqlite/core/test_bot_chat_archive_retire.py | 3 failed, 4 passed | lane 44 archive change and gateway/run_config_loaders.py |
| tests/persistence_sqlite/core/test_checkpoint_conn_macos_barrier.py | 3 failed, 1 warning | another lane's file (07, 08, 44 or kanban), first error: `AttributeError: hermes_state.SessionDB has no attribute '_ckpt_conn'` |
| tests/persistence_sqlite/core/test_deployed_root_container_shape.py | 2 failed, 12 passed | another lane's file (07, 08, 44 or kanban), first error: `AttributeError: module 'hermes_cli.kanban_db' has no attribute 'KanbanLiveBoardRefusedError'` |
| tests/persistence_sqlite/core/test_finalization_retires_writer.py | 2 failed, 3 passed | another lane's file (07, 08, 44 or kanban), first error: `TypeError: gateway_writer() got an unexpected keyword argument 'lockguard'` |
| tests/persistence_sqlite/core/test_fts_index_fail_open.py | 2 failed, 4 passed | another lane's file (07, 08, 44 or kanban), first error: `NameError: name 'SessionDB' is not defined` |
| tests/persistence_sqlite/core/test_fts_rebuild_admission.py | 1 failed, 19 passed | gateway/run_config_loaders.py, as above |
| tests/persistence_sqlite/core/test_hold_stack_sample_and_worker_patience.py | 1 error | another lane's file (07, 08, 44 or kanban), first error: `ModuleNotFoundError: No module named 'hermes_state_lockowners'` |
| tests/persistence_sqlite/core/test_interrupt_close_session_lookup.py | 1 failed, 7 passed | another lane's file (07, 08, 44 or kanban), first error: `AttributeError: 'StoreHolder' object has no attribute 'most_recent_interrupt_close_session'` |
| tests/persistence_sqlite/core/test_live_db_guard_ancestry.py | 2 failed, 14 passed | lane 08 (`_state/guard.py`); passes on the upstream target |
| tests/persistence_sqlite/core/test_production_root_anchor.py | 2 failed, 6 passed | another lane's file (07, 08, 44 or kanban), first error: `AttributeError: module 'hermes_cli.kanban_db' has no attribute '_production_kanban_roots'` |
| tests/persistence_sqlite/core/test_routing_write_isolation.py | 1 failed, 1 passed, 1 skipped, 1 error | another lane's file (07, 08, 44 or kanban), first error: `AttributeError: module 'hermes_state' has no attribute '_IMPORT_DEFAULT_DB_PATH'` |
| tests/persistence_sqlite/core/test_runtime_restore_mutation.py | 1 error | FOLLOWUP 4 |
| tests/persistence_sqlite/core/test_session_list_denorm_acceptance.py | 9 failed, 11 passed | another lane's file (07, 08, 44 or kanban), first error: `AttributeError: 'StoreHolder' object has no attribute 'backfill_effective_last_active'` |
| tests/persistence_sqlite/core/test_session_list_denorm_reland.py | 12 failed, 13 passed, 1 skipped | another lane's file (07, 08, 44 or kanban), first error: `KeyError: 'session_list_denorm'` |
| tests/persistence_sqlite/core/test_token_guard_noop_skip.py | 28 failed, 1 passed | another lane's file (07, 08, 44 or kanban), first error: `AttributeError: <class 'persistence.sqlite._holder.StoreHolder'> has no attribute '_own_profile_name'` |
| tests/persistence_sqlite/core/test_wal_checkpoint_guard_refresh.py | 1 error | another lane's file (07, 08, 44 or kanban), first error: `ModuleNotFoundError: No module named 'hermes_state_lockguard'` |
| tests/persistence_sqlite/core/test_write_lock_hold_history.py | 1 error | another lane's file (07, 08, 44 or kanban), first error: `ModuleNotFoundError: No module named 'hermes_state_lockowners'` |
| tests/persistence_sqlite/core/test_write_lock_holder_ledger.py | 1 error | another lane's file (07, 08, 44 or kanban), first error: `ModuleNotFoundError: No module named 'hermes_state_lockowners'` |
| tests/persistence_sqlite/core/test_writer_autocheckpoint_off.py | 1 error | another lane's file (07, 08, 44 or kanban), first error: `ImportError: hermes_state_wal has moved: import sqlite_support` |
| tests/persistence_sqlite/core/test_writer_conn_thread_safety.py | 1 failed, 4 passed | another lane's file (07, 08, 44 or kanban), first error: `NameError: name 'SessionDB' is not defined` |
| tests/persistence_sqlite/core/test_writer_mutex_patience.py | 1 failed, 5 passed | not attributed: `test_queued_token_delta_survives_a_mutex_refusal` times out; the file passes on the upstream target. Its path is `_store/usage.py` (lane 44) and `_holder.py` (lane 08), neither mine |
| tests/persistence_sqlite/workers/test_runtime_worker_children.py | 1 failed, 4 passed | gateway/run_config_loaders.py, as above |
| tests/persistence_sqlite/workers/test_runtime_worker_history.py | 1 failed, 2 passed | FOLLOWUP 1 |
| tests/persistence_sqlite/workers/test_runtime_worker_metadata.py | 1 error | another lane's file (07, 08, 44 or kanban), first error: `>>>>>>> 8868ca718caa2783317e0ea144fcdfdc73bb93f5:tests/persistence_sqlite/workers/test_runtime_worker_metadata.py` |
| tests/test_hermes_state_messages.py | no summary: every case errors at setup | lane 08 owns the file; its fixture uses `SessionDB._FTS_REBUILD_MIN_PAUSE`; not graded |
| tests/test_undo_redo_stack.py | 5 failed, 13 passed, 1 warning | FOLLOWUP 5; the other 13 cases (undo, redo, restore) pass |

Not run (operator ruling 01:20 PST, blocked by other lanes' files): the gateway, TUI and CLI undo files (test_undo_redo_half_turn.py,
test_undo_error_honesty.py, test_composite_carrier_rewind.py, tests/tui_gateway/test_undo_redo.py), test_voice_restart_cancel_recovery.py and
test_413_compression.py. I tried them once on a tree with every lane's wip on top; they failed at setup or import, so that try grades nothing.

## Checks

- Conflict markers (all four tokens) in the 28 files: 0. All 28 parse as Python; lane-23.json parses.
- Duplicated function, class or test names in one scope: none, apart from upstream's own `reactions` property and its setter in tests/contracts/_reference/conversation/transcript_store.py.
- Function names against both sides: every upstream name is in the new files, except the one renamed test noted above. Every name the fork added in the five deleted modules exists in the new layout. Names both sides had and upstream dropped: `_dedupe_replayed_user`, `_legacy_display_page`, `get_message_reactions`, `get_resume_message_count`, `has_archived_messages`, `_valid_branch_payload`, `_valid_compress_payload`, `_valid_editor_fingerprint`, `validate_action`, `_index`, `_replays_as`. Of these the fork had changed only `_dedupe_replayed_user` and `validate_action`; both are answered above.
- `_store/coverage.py` is upstream's text unchanged, so it is not in this commit.
