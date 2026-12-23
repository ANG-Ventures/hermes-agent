# Lane 23 (t_6ec47c3a) WIP, host shutdown 2026-12-23

NOTHING HAS BEEN TESTED. The files compile (py_compile); no test file has been run. Remove this file and
`docs/sync/review/ledger-20261222-s3/lane-23-wip/` before the final commit on `parity/s3/lane-23`.

## Resume
Fresh clone, staged merge per the brief, then copy the files listed in lane-23-wip/mine.txt from this branch over it.
(The edit_*.py scripts there made the edits; paths inside are hardcoded to the old workspace. Reference only.)
Then `git rm` the five hermes_state_*.py below and run scaffold.sh 23 (brief, "Testing in a half-merged tree").
Overlay lane 08's branch (parity/s3/lane-08-wip was 0c3323cf65b) for the tests: my code imports its
persistence/sqlite/_last_active.py, _store/fork_undo.py and two errors in persistence/core/errors.py. Lane 07's
columns in _schema_ddl.py (effective_last_active, redo_count) are needed too.
uv: ~/.hermes-worker/tools/uv-0.13.5-linux-x64/uv. `uv sync` fails until the scaffold has filled pyproject.toml.
Tests that start a gateway: limit to 16 cores with taskset on 256-thread hosts.

## Written (untested)
- Deleted: hermes_state_messages.py, _mutations.py, _api_content.py, _coverage.py, _detached_results.py
- Fork behaviour carried into persistence/ : _store/messages.py, messages_sql.py, api_content.py, detached_results.py,
  mutation_transcript.py (conflict resolved), rewind.py, tool_preview.py, transcript_paging.py,
  sqlite/conversation/messages.py, conversation/messages.py, authority/runtime.py, sqlite/authority/_mutation.py
- New: session_rules/fork_markers.py. Reference backend: tests/contracts/_reference (5 files)
- Conflicts resolved: tests/gateway/test_undo_rewind_session.py, .../test_append_messages_batch.py
- Repointed: tests/persistence_sqlite/core/test_archive_compact_lock_scope.py
- Interface for the other store lanes: comment 716189 on t_f43b8ee8. include_timestamp now defaults to True.

## Left
1. _store/coverage.py is still upstream's text. The fork's change to _resolve_carried_row_ids (a held dict with no row
   id and no timestamp matches by UNIQUE identity) is not carried. Upstream's _legacy_coverage_id says never search by
   text, and its replay dicts now always carry the timestamp: decide, and record it in the ledger.
2. tests/persistence_sqlite/core/test_archive_retires_routing.py: still imports hermes_state; repoint to persistence.
3. tests/hermes_state/test_rewind_surfaces_invariant.py is deleted; put its half-turn case (gateway undo 2*n) against the
   new tests/persistence_sqlite/conversation/test_rewind_surfaces_invariant.py or the gateway test.
4. broken_test_importers: tests/agent/test_redact_served_replies_logs.py, tests/discord/test_restart_backfill_steered_message.py
5. New tests: the five fork reads, unless_flag, display_metadata_patch, clear_api_content, half_turn/restore mutation
   (both backends), under tests/contracts/. Check generated gateway contracts for the new `restore` operation.
6. Reference backend: preserve_unparseable_tool_calls has no effect there (it stores decoded calls).
7. TranscriptRead/replay: timeline.get_session_messages_around does not restore an oversized prompt's original; decide.
8. Run the store test files, then write docs/sync/review/ledger-20261222-s3/lane-23.md and lane-23.json (resolved, deleted,
   extra_edits, followups; answer every moved_functions row and registry rows 55 and 68).

## FOLLOWUP for other lanes
- agent/message_metadata.py (lane 31): re-export OVERSIZED_USER_PROMPT, UNANSWERED_VOICE_NOTE_KEY from session_rules/fork_markers.py
- persistence/sqlite/workers/_lifecycle.py (lane 44): use ACTIVE_CLONES_SQL, ACTIVE_USER_ROW_BY_UID_SQL and
  _update_row_with_metadata_on_conn; the worker append receipt passes recompute_last_active
- hermes_undo.py (no lane): reads store._db; needs the new storage interface
