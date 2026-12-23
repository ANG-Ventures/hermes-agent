# Lane 21 (state-store) ledger, parity slice 2 (upstream v0.23.0)

Card t_a4ac2ba2. Ours 387f58d33da3, theirs 2bd378ed1b8d, base 818c13be1dc4. Conflict fingerprint reproduced: `24cfa78d683c...`.
25 files: 24 resolved, 1 kept deleted. 3 `extra_edits`. Lint normalising (R4) was used on all Python files before the three-way merge.

## Files

- `hermes_state_messages.py`: upstream structure. The bodies moved to `_append_messages_in_transaction`, `replace_messages_in_transaction`, `_archive_and_compact_on_conn` and `rewind_in_transaction`, so the fork's row ids, secret masking, recency recompute, duplicate-tool-result check, display prescan and orphan guard went with them. `_reconcile_display_orders` keeps the fork's prescan and applies upstream's summary-carrier fold and stored-slot rule. `set_user_message_content` takes upstream's `display_metadata` (replace) and the fork's `display_metadata_patch` (merge) and `clear_api_content`; the patch is now keyword-only, and no caller passes it by position. Risk: secret masking runs in the batch append and in the row bind, as before; the worker append path gets only the bind.
- `hermes_state_sessions.py`: upstream structure. Row creation goes through `insert_session_row_in_transaction`, wrapped in the fork's recency recompute. Archive is the fork's contract (ends live rows, drops their routes) with upstream's `notify` event. `_set_lineage_column_in_transaction("archived")` now uses the same contract, so upstream's canonical archive mutation cannot leave an orphaned route. The dormant denormalized list is skipped when `local_created_sources` is given.
- `hermes_state_compression.py`: child row insert is the union of `created_source` (upstream) and `system_prompt_static_len` (fork).
- `hermes_state_usage.py`: `flush_for_read` from upstream. The fork's no-op check now knows that an unset surface (`unknown`, `local`, empty) can be replaced, or the write would be skipped.
- `hermes_state_gateway.py`: `replace_gateway_routing_entries` returns upstream's retired keys and still takes the fork's `retired_keys` input. The two are unrelated.
- `hermes_state.py`: fork methods kept. The list tail calls upstream's `project_compression_tips` function. Eight fork signatures got explicit `| None`, which upstream's lint requires.
- `hermes_state_repair.py`: upstream's `directory_only` name. A vanished sidecar is skipped, a vanished main database still refuses (fork).
- `hermes_state_common.py`, `hermes_state_coverage.py`, `hermes_state_guard.py`, `hermes_state_portability.py`, `hermes_cli/session_schema_history.py`: union. Upstream's `_TEST_RUNNER_SCRIPT` is absent from the guard because the fork keeps the test-context check in `hermes_test_context.py`.
- `hermes_cli/config_backups.py`: upstream's file. Both sides had made the same byte-compare fix.
- `hermes_cli/backup_sqlite.py`: upstream's one-step WAL copy and stepped rollback copy, with the fork's stall and budget limits. The fork's `_pin_read_snapshot` is gone: a one-step copy already reads one snapshot. Risk: during a one-step WAL copy the progress callback runs only at the end, so stall and budget cannot interrupt it.
- `hermes_cli/backup.py`: upstream structure (`_import_members`, exclusive maintenance). The fork's cron pair restore was put back in `_import_members_exclusive` and `_restore_quick_snapshot_exclusive`. The cron runtime database is not reserved as a separate home; the pair uses its own lock.
- `gateway/session_persistence.py`: fork load order (reads with the lock released, alias redirect, then prune) with upstream's origin healing, chat labels and retired-route handling. The mirror rewrite runs after the alias redirect, because a save before it can be refused as a key conflict. `strip_retired_mirror_routes` first drains the fork's mirror writer, so a queued older snapshot cannot bring the route back. Risk: origin healing reads the database under the store lock, for entries without an origin only.
- `agent/session_persistence.py`: both. Upstream's durable-uid guard and the fork's in-place re-persist, superseded-turn gate and row ids. A rewrite that falls back to an append is never marked as restored, so it always lands.
- `agent/trace_upload.py`, `tools/session_search_tool.py`: upstream plus the fork's git environment and wording.
- `tests/hermes_state/test_hermes_state.py`: kept deleted. Upstream's changes since the base: one moved test, one id shape, lint. See the two test FOLLOWUPs.
- `tests/hermes_cli/test_backup.py`: the two retention tests that also exist in `test_backup_retention_roundtrip.py` were dropped here.
- `tests/agent/test_api_content_sidecar.py`, `test_message_sequence_repair.py`, `test_session_activity_persist.py`, `tests/hermes_cli/test_config_backups.py`: union, no test name lost.

Extra edits: `hermes_cli/backup_cron_prompts.py` publishes through the fork's `store_pair.publish_definitions`; `hermes_state_api_content.py` takes `display_metadata_patch`; `hermes_state_detached_results.py` updates session recency.

## Registry features

- row 3 (chat model pins): `_seed_chat_model_pins_locked` is still called in `_ensure_loaded_locked` (`gateway/session_persistence.py` line 383). The rest is in `gateway/session.py`, not this lane.
- row 41 (delegation fallback_providers): `config_backups.py` holds none of its code. Nothing to carry.
- row 55 (WAL checkpoint on its own connection): `_kick_wal_checkpoint`, `_checkpoint_conn_locked` and `_try_wal_checkpoint` kept in `hermes_state.py` (lines 1839, 1849, 1864). Read, not exercised.
- row 68 (reply before post-turn hooks): the state files hold no code I could tie to it. Nothing was removed for it.
- row 72 (`mark_user_stopped` single-row write): `_save_entry` (`gateway/session_persistence.py` line 800) keeps the fork body. The probe read the stop marker back from `gateway_routing` right after the call.

## Follow-ups

- FOLLOWUP: agent/runtime_session_store.py and agent/runtime_session_compression.py (no lane, new upstream modules) need the fork's keyword arguments on the worker store facade: `append_messages_batch(..., row_ids_out=None, recompute_last_active=False)`, `update_system_prompt(..., static_prefix_len=None)`, `publish_compression_child(..., static_prefix_len=None)`. The agent flush passes the first two on every write, so a worker process that uses this facade raises TypeError on its first flush. `row_ids_out` can be filled from the annotations the append already returns.
- FOLLOWUP: agent/runtime_session_lifecycle.py (no lane) needs `display_metadata_patch=None` on `set_message_api_content` and `set_user_message_content`, `clear_api_content=False` on the latter, plus the fork methods the flush calls and the facade does not define: `update_message_finish_reason`, `resolve_active_row_id`, `active_user_row_by_message_uid`. The worker-side handlers for `session.message_api_content` and `session.user_content` need the same fields.
- FOLLOWUP: hermes_state_mutation_transcript.py (no lane) `rewind_in_transaction` needs a `require_user_role=True` keyword that skips the 'must be a user message' check when False. `rewind_to_message(require_user_role=False)` (half-turn undo) passes it and raises TypeError until then. The default path does not pass it and works now. The orphaned-tool-row guard runs in `rewind_to_message` only; callers that use `rewind_in_transaction` directly do not get it.
- FOLLOWUP: tests/cron/test_store_pair.py (no lane) lines 989-1001 patch and call `backup._load_cron_jobs_doc` and `backup.restore_cron_prompt_fields_if_degraded`. Both moved: use `hermes_cli.backup_cron_prompts` (same names).
- FOLLOWUP: tests/test_hermes_state_core.py (no lane) `TestListCronJobRuns._seed_run` (line 2754) needs upstream's id shape `cron_{job_id}_20261011_{idx:06d}`, and the two asserts on `cron_alpha_00000000` need `cron_alpha_20261011_000000`. The run lookup now matches only the scheduler's date_time shape; the probe confirmed the old id is not listed.
- FOLLOWUP: tests/test_hermes_state_search.py (no lane) line 1788 `test_optimize_settle_refuses_pending_backfill` should be deleted. Upstream moved it to tests/hermes_state/test_fts_layout_drift.py and changed it, because a fresh store is now stamped at creation.

## For the operator

No OPERATOR-DECISION lines. I saw no config default changed in these files.

## Old fork faults found, not fixed here

Both exist at 387f58d33d and are carried unchanged.

- `agent/session_persistence.py` `_db_flush_repersist_in_place` calls `set_message_api_content` without its `api_content` argument, and that method only updates user rows. So a /steer appended to a stored tool result is never saved: it logs "tool api_content re-persist failed" and continues. Came in with 2d966948b0 (#1624).
- Deleting a compression child leaves its parent's `effective_last_active` too new. Reproduced on an unmodified fork tree. It only affects the dormant `dashboard.session_list_denorm` list.

## Checks

    conflict markers in the 27 files: 0
    py_compile: 27 of 27
    ruff 0.15.22, upstream's ruff.toml: All checks passed
    names on one side and missing from the result: only _pin_read_snapshot, _TEST_RUNNER_SCRIPT and the two moved tests

    duplicate function, class or test names inside a file: 0
    json manifest: parses

The name comparison (functions, classes, methods, module-level names, against base, ours and theirs) ran on all 27 files, so it covers every file that was lint-normalised. The SQL I merged by hand (child session insert, row insert, archive, content updates, reconcile) was executed by the probe below, not only counted.

The three extra edits and the clean-merged code they touch were read once as merged: the mixins are bound in `SessionDB`, `append_delegation_delivery` and the two sidecar writers exist once, and `rewind_in_transaction` and the worker store facade gave the first three FOLLOWUPs.

Test files, all five resolved ones: NOT RUN (card rule, and `tests/conftest.py` still has another lane's markers).

A throwaway probe script (not committed) ran the merged modules: 15 groups, 15 passed on the last run. Files of other lanes that still had markers were replaced by upstream's text, and seven of them by a mechanical mix of both sides, so this is not proof of the assembled tree. SQLite there was 3.46.1, which makes `state.db` use journal_mode=DELETE, so SessionDB was not exercised in WAL mode. Three probe expectations were changed after they failed: the two old faults above, and one that was wrong (a re-handed tool result whose text was edited is inserted as a new row, by upstream's design). It covered session create, append, archive, compaction, rewind, list parity, token accounting, delegation delivery, agent flush, database copy (WAL and rollback), cron pair snapshot and import, prompt repair, and retired routes in the mirror.
