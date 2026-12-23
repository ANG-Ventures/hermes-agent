# Parity slice 3, lane 44 (store-sessions), card t_7d1a8f3b

Base 3307790714c3, upstream 8868ca718caa. Conflict fingerprint matched the brief: cfc9b604f4d8f015a64e0e97eaad6b282891b224ad0d2ec6426ac052148b7cdb.
Method: ruling R3-1. Upstream's `persistence/` structure is kept and the fork's behaviour is put back into it. This commit does not build alone: it needs lanes 07, 08 and 23.

Path prefix below: `_store/` = `persistence/sqlite/conversation/_store/`.

## Files

| File | Choice | Why, residual risk |
|---|---|---|
| hermes_state_sessions.py | deleted | Fork changes carried to `_store/sessions.py`. |
| hermes_state_usage.py | deleted | Carried to `_store/usage.py`. |
| hermes_state_compression.py | deleted | Carried to `_store/compression.py`, `persistence/authority/coordination.py` and its SQLite side. |
| hermes_state_gateway.py | deleted | Carried to `persistence/sqlite/gateway/routing.py` and `_store/gateway.py`. |
| hermes_state_runtime.py | deleted | Carried to `persistence/sqlite/workers/_receipt.py`. The `restore` generation check is in lane 23's `_mutation.py`. |
| hermes_state_portability.py | deleted | Carried to `persistence/sqlite/housekeeping/_portability.py`. |
| hermes_state_titles.py | deleted | Carried to `_store/titles.py`. |
| hermes_state_worker_context.py | deleted | Carried to `persistence/sqlite/workers/_context.py`. |
| tests/hermes_state/test_session_turn_lease.py | deleted | The fork's added cases are in `tests/persistence_sqlite/authority/test_session_turn_lease.py`. |
| persistence/sqlite/workers/_compression.py | merged, 3 hunks | Upstream signatures (`holder`, `AuthorityRefusal`) plus `static_prefix_len`, `recompute_last_active`, `include_timestamp`. Needs lane 23's `_rows_to_conversation(include_timestamp=)`. |
| persistence/sqlite/workers/_lifecycle.py | merged, 1 hunk | Fork row handlers (metadata patch, sidecar clear, finish reason, active row, row by uid). Upstream's metadata merge (`_MERGE_DISPLAY_META`) is kept. |
| tests/persistence_sqlite/coordination/test_compression_busy_retry.py | merged, 3 hunks | Fork's `lease_waits` witness replaces upstream's stopwatch. |
| tests/persistence_sqlite/workers/test_runtime_worker_metadata.py | merged, 2 hunks | Upstream's fixtures, fork's call shape without `preflight_compressed` (see FOLLOWUP lane 28). |
| 7 fork-only tests under tests/persistence_sqlite/core/ | new folder, repointed | From `SessionDB` methods to `function(holder, ...)`. Three expectations changed, see "Changed expectations". |

Extra edits nobody owned: `persistence/conversation/{lineage,sessions,usage}.py`, `persistence/gateway/routing.py`, `persistence/sqlite/conversation/{lineage,sessions,usage}.py`, `persistence/sqlite/gateway/routing.py`, and the matching files in `tests/contracts/_reference/`. They carry the fork arguments through the storage interface.

Not needed from the table's extra edits: `_admission_store.py`, `_runtime.py`, `_routes.py`, `_store/portability.py`, `agent/runtime_session_{lifecycle,store}.py` (the fork's changes there merged cleanly).

## Moved functions (all 37 rows)

- `_publish_child_session_row`, `publish_compression_child`, `_publish_compression_child_on_conn`: `_store/compression.py`. `static_prefix_len`, recency recompute after the parent closes, and an `archived` parent still rotates.
- `acquire_session_turn_lease`: `persistence/authority/coordination.py::acquire_turn_lease_waiting`, with `wait_notice_backoff` and `wait_notice_max_interval_seconds`. This also settles the one `call_signature_breaks` row (`agent/runtime_session_store.py:711`).
- `record_gateway_session_peer`: `SQLiteRoutingRepository.record_session_peer`. Recency recompute; no early return for ancestors.
- `save_gateway_routing_entry`: `upsert_routing_entry`, with the check outside the write lock and `timings`.
- `replace_gateway_routing_entries`: `replace_routing_entries`, with `retired_keys` and the uniqueness check. New here: the check runs on a reader snapshot, because upstream's test forbids fetching every route under the lock.
- `list_gateway_sessions`: `_store/gateway.py`, ranking ids before joining the prompts.
- `adopt_orphaned_gateway_session`: `adopt_orphan`, recompute for both rows.
- `_attach_import_parents`: `persistence/sqlite/housekeeping/_portability.py`, recompute.
- `mutate_runtime_session`: lane 23 (`_mutation.py`), they confirmed `restore` is in.
- `_worker_append`, `_worker_usage`: `workers/_receipt.py`. `worker_prompt`: `workers/_context.py`.
- `_delete_delegate_children`, `_insert_session_row`, `end_session`, `reopen_session`, `update_session_meta`, `update_system_prompt`, `_set_lineage_column_in_transaction`, `set_session_archived`, `_auto_archive_lineage`, `_list_row`, `list_sessions_rich`, `session_count_by_source`, `delete_session`, `delete_sessions`, `delete_empty_sessions`: same names in `_store/sessions.py`.
- `_token_update_sql`, `_MODEL_USAGE_UPSERT_SQL`, `_MODEL_USAGE_FIELDS`, `update_token_counts`, `_update_token_counts_in_transaction`, `_record_model_usage`, `record_auxiliary_usage`: same names in `_store/usage.py`.
- `_coalesce_token_deltas`: `persistence/sqlite/_holder.py`, lane 08.

Added fork names: `ARCHIVE_END_REASON`, `_archive_lineage_rows`, `_unarchive_lineage_rows` (`_store/sessions.py`); `_USAGE_UNKNOWN_FLAGS`, `_LAST_TURN_FLAGS`, `_LAST_TURN_COUNTERS`, `_flag`, `_token_guard_is_noop` (`_store/usage.py`); `get_session_turn_lease_holder` (`_store/compression.py`, also `coordination.turn_lease_holder`); `set_auto_title_if_empty` (`_store/titles.py`).

`_archive_lineage_rows` takes `provenance_sql` instead of `auto_archived_sql`, because upstream's `auto_archive_lineage` verb passes its own provenance through `_set_lineage_column_in_transaction`. Without that the idle sweep would mark its archives as deliberate.

## Fork behaviour and the test that guards it

- Denormalised session-list recency on every parent, end, reopen, delete and import write: `test_session_list_denorm_acceptance.py`, `test_session_list_denorm_reland.py`.
- Token write skips a no-op guard upsert, in one transaction: `test_token_guard_noop_skip.py`.
- Unknown-usage flags, last-turn split, `cost_status` per row, stored static prefix length: `tests/persistence_sqlite/conversation/test_fork_usage_and_prompt_fields.py` (new).
- Archiving ends live rows and drops their routes, deliberate and idle sweep: `tests/contracts/gateway/test_routing.py::test_archiving_ends_the_live_row_and_drops_its_routes` (new).
- One routing identity, one key: `tests/contracts/gateway/test_routing.py::test_a_route_save_that_would_double_an_identity_is_refused_whole` (new).
- Lease holder read under a held write lock, notice back-off: `test_session_turn_lease.py` (5 cases added).
- Worker receipts carry the fork fields: `tests/agent/test_runtime_session_store_fork_fields.py`.
- Half-turn rewind and restore: `test_runtime_restore_mutation.py`.

NO-GUARD: `list_gateway_sessions` ranking ids before joining prompts. The result is covered, the temp-file size is not.
NO-GUARD: `upsert_routing_entry(timings=...)` stage times.
NO-GUARD: the warning logged on an explicit `system_prompt=NULL` write.
NO-GUARD: `retired_keys` exempting an alias from the uniqueness check at store level.

## Changed expectations in tests

- `created_source`: upstream now replaces any unset value, not only NULL. `_token_guard_is_noop` and its test follow that rule.
- A token write after a delete is refused (`AuthorityRefusal: not_found`) instead of recreating the row. Upstream's tombstone rule; the fork's old case expected recreation.
- Two upstream contract tests said an archived row stays in the open listing and in peer recovery. The fork ends archived rows, so both now assert that.
- `test_bot_chat_archive_retire.py`: a live Bot Chat ends as `archived`; a reaped one still has its reason cleared.
- `test_writer_mutex_patience.py`: patience is patched on the holder, because the fork sets the transcript patience per instance.

## Registry features

- Row 55, PASSIVE WAL checkpoint on its own connection: the code is in `persistence/sqlite/_holder.py` (lane 08). None of my files held it. `test_finalization_retires_writer.py` uses that connection.
- Row 68, reply before post-turn hooks: no code in my files. The row lists them only because they matched `hermes_state_*`.

## Follow-ups for other lanes

FOLLOWUP: persistence/sqlite/housekeeping/maintenance.py (lane 07): the two sweeps `prune_empty_ghost_sessions` and `prune_stale_open_empty_sessions` need `_collect_orphan_effective_last_active_targets(conn, chunk)` before `UPDATE sessions SET parent_session_id = NULL` and `_recompute_effective_last_active_many(conn, roots + orphans)` after the `DELETE FROM sessions`, as lane 07's wip 1225738c3b20 already does in `prune_sessions`.
FOLLOWUP: tests/contracts/_reference/housekeeping/maintenance.py (lane 07): `auto_archive_lineage` must end with `self._backend.sessions._stamp_archive_end(self._backend.scope, ids, archived=True)`, where `ids` are the lineage ids present in the table. I had this edit and dropped it because lane 07 also changes the file. Red without it: `test_archiving_ends_the_live_row_and_drops_its_routes[in_memory-idle-sweep]`.
FOLLOWUP: tests/persistence_sqlite/core/_wal_generation_harness.py (lane 07): `gateway_writer(tmp_path, *, lockguard=True)` from the fork, which sets `HERMES_TEST_NO_WAL_LOCKGUARD=1` in the child.
FOLLOWUP: persistence/sqlite/conversation/sessions.py (lane 11 also edits it): lane 11 adds `search_by_title` and one import; I add `static_prefix_len` to `update_system_prompt`. The hunks do not overlap. Merge the two files, do not take one whole.
FOLLOWUP: agent/turn_context.py (lane 28): drop `preflight_compressed` from `_stamp_api_content_sidecar` and `_append_multimodal_context`, as on the fork, or `test_runtime_worker_metadata.py` needs the argument back.
FOLLOWUP: agent/session_persistence.py (lane 33): pass `recompute_last_active=True` on the flush and keep the `_persist_superseded` gate.
FOLLOWUP: hermes_cli/config_defaults.py (lane 03): keep `dashboard.session_list_denorm: False`.
FOLLOWUP: tests/contracts/authority/test_mutation_commands_contract.py (lane 23): the union case needs `restore`. Lane 23 reports it done.
FOLLOWUP: tests/persistence_sqlite/conversation/test_detached_result_lineage_index.py (lane 23): 6 cases reject `SCAN ancestors`. That is the recursive CTE of lane 08's recency root walk, not a table. Allow that plan line.
FOLLOWUP: tests/gateway/test_session_store_lock_off_io.py (lane 34): its fake stores lack `retired_keys` and `timings`. Lane 34's wip checks for the keywords first, so this may be moot.

Known gap, same as on the fork: `create_exclusive` (API server) and the two `bot_room` inserts write no recency, so such a session is missing from the denormalised list until its first message.

OPERATOR-DECISION: none.

## Checks

- Conflict markers in resolved, extra and new files: 0. All Python files compile.
- Upstream names: all present, except `test_latest_for_peer_still_finds_hidden_and_archived_rows`, renamed because its expectation changed.
- Fork names gone from the two worker files: `_migrate_worker_automation` (upstream: `_migrate_rotation_automation`), `CompressionSnapshot`, `authorize`, `get_session` (upstream: `_ReceiptView`, `_authorize`), `insert_session_row_in_transaction` (upstream moved it to `_store/worker_lifecycle.py`).
- Duplicate function or class names in one scope: 0.
- `ruff check`: clean on the files checked. `scripts/ci/check_backend_imports.py`: no finding in my files.

## Tests

Tree: my files, plus the pushed wip of lanes 08 (0c3323cf65b) and 23 (4da649a9a43), upstream's side for everything else, and a test-only stand-in for lane 07's columns. One process per file, on nas-fleet.

Run of 277 files (all of `tests/contracts`, `tests/persistence_sqlite/{workers,gateway,coordination,authority}` and my own test files): 268 green, 9 red.
An earlier run of all of `tests/persistence_sqlite` had more red files under `core/`. Those outside my list were not all traced; the ones I opened failed on names or files of other lanes.

| Red file in the 277 | Class |
|---|---|
| test_mutation_commands_contract.py (1) | lane 23: `restore` in the union |
| test_finalization_retires_writer.py (2) | lane 07: harness `lockguard` |
| test_bot_chat_archive_retire.py (2) | lane 32: `provider_routing_agent_kwargs` import |
| test_runtime_worker_children.py (1) | lane 32: same import |
| test_session_list_denorm_acceptance.py (2) | lane 07: green with the maintenance and profile-repair recompute simulated |
| test_session_list_denorm_reland.py (5) | 1 lane 07 (green when simulated), 1 lane 03, 3 lane 33 |
| test_runtime_worker_metadata.py (1; two processes ran it) | lane 28: green with `preflight_compressed` optional |

Changed after that run:
- `include_timestamp` now reaches `_rows_to_conversation` and defaults to True, at lane 23's request. NOT RUN: lane 23's matching change is not in its pushed wip, so every worker history read raises TypeError until that lands.
- `test_writer_mutex_patience.py`: 6 passed.
- The reference `auto_archive_lineage` edit was dropped (see the lane 07 follow-up). Not rerun.
