# Lane 22 (t_7d0240b4) WIP notes, stopped because gpu-box is being powered off

Files done: all 24 lane files are resolved, no markers, Python compiles. Files left to resolve: none.
Work left: write lane-22.md and lane-22.json, run the rest of the test files (table below), push as parity/s3/lane-22.
Fingerprint matched cfc9b604f4d8. Name comparison: no fork-only or upstream-only name lost. Gone names are ones upstream moved or removed:
`_restore_snapshot` (now `_restore_existing`), `SKILLS_DIR`/`_skills_dir` of skill_manager_tool (now tools.skills_tool), steer markers, sanitize_context and the note regexes (now session_rules.turns).
Extra edits: every file in this commit that is not in the lane's file list. No lane owns them. List them in lane-22.json.

## Choices for the ledger
- agent/prompt_builder.py: fork parse cache plus upstream boot warm-up (the `prepared` header feeds the cached parse). The cache stores descriptions at 1024 chars and clips on read, because skills.index_desc_limit is new. Promoted rows also fold line breaks. Stale-utils bridge kept.
- agent/background_review.py: both sides. The memory-only prompt of a skip_skills veto gets the mem0 clause again.
- agent/memory_manager.py: fork turn handles, idle executor, reindex after init, plus upstream fork suppression, history, cron retention, urls=. Calls redact_for_egress(keep_phone_numbers=True), upstream's name. The sender-prefix strip no longer eats "[IMPORTANT: ...]".
- tools/skill_manager_batch.py: fork dirs resolved once and op pins, plus upstream claims, provider refusal and by-target rollback. An op that raises has its existing target rolled back too (NO-GUARD).
- tools/skill_manager_tool.py: HERMES_HOME kept only for the shared-skills root. The target lock also covers unmounted library skills (NO-GUARD). compat_args gains local and justification. The shorter description keeps the shared-tree text.
- tools/skills_tool.py: upstream's per-root rows plus fork _body_description, _redirect_to, _view_ambiguous.
- agent/system_prompt.py: compact_skill_index read repointed to agent.subagents.config (the old import failure was swallowed by except).
- hermes_cli/subcommands/memory.py: names mem0 only (R3-4).
- agent/skill_utils.py: two fork functions called the removed _load_raw_config (NameError); now _load_skill_config.
- agent/curator_shared.py: build_subprocess_env comes from terminal_backends.local.

## FOLLOWUP lines
- session_rules/turns.py (lane 33): _INTERNAL_NOTE_RE must accept `(?:authoritative|untrusted) reference data`, else our own recalled-memory note is not stripped. Test: test_memory_manager_label.py (5 red without, 1 with; the last needs SessionDB.replace_messages, lane 23).
- agent/redact.py (lane 13): redact_for_egress keeps the keyword keep_phone_numbers together with urls; keep register_credential_redaction_value (mem0 imports it).
- hermes_cli/_subprocess_compat.py (lane 11): keep GIT_OPTIONAL_LOCKS=0 in bounded_git_probe. Test: test_coding_context.py index_lock (green with it).
- gateway/session_context.py (lane 34): keep resolve_current_session_id. tools/skills_tool.py swallows the ImportError, so session skill groups stop silently. Test: test_skills_tool_session_groups.py.
- tools/context.py (lane 45): propagate_context_to_thread carries the log session tag. Test: test_background_review_session_tag.py.
- tools/toolsets.py (lane 45): mem0_remember in the core tools. Test: test_background_review_mem0_remember.py.
- plugins/memory/mem0/__init__.py (lane 50): agent.daemon_pool. Test: test_memory_user_id.py (7 green with it).
- hermes_cli/config_defaults.py (lane 03): curator ages 60/120. Test: test_curator_ladder_prism_round1.py.
- approval/write_approval.py (lane 13): _create_preview and the staged create preview. Test: test_skill_manager_neardup.py (5 red).
- profile export (lane 11): still leave out .skill_parse_cache.json. Test: test_skill_parse_disk_cache.py (1 red).

## Other reds, BLOCKED-BY
- lane 31 agent/message_sanitization.py: test_background_review_input_budget.py.
- lane 38 agent/turn_finalizer.py: test_turn_finalizer_background_review_no_parent_failure.py (cause inferred, not traced).
- lane 28 agent/turn_context.py: test_skill_search.py does not collect, so tools/skill_search.py against find_all_skills(with_paths) is UNTESTED.
- lane 50 kanban_worker_hosts import: one test in test_prompt_builder.py.
- lane 32 gateway/run_config_loaders.py: test_local_context_ref_turn_text.py; test_context_ref_expansion_runtime.py also fails to collect (not read).
- lane 02 tests/conftest.py, lane 21 kanban_db: test_local_refine_skips_memory_provider.py and test_curator_lock.py; the other tests/hermes_cli errors were not read one by one.

## Tests
Scaffold tree, one file at a time through the test gate. The rerun tree also held stand-ins for the lane 33, 50 and 11 lines above (not shipped).
Columns: rc, file, result. First pass, then rerun after fixes, then the rest of the list (stopped early, reds not triaged).
Also run after the rerun: test_skill_parse_cache.py 7 passed, test_background_review_plugin_skip.py 5 passed (one new test in each).

```
0 tests/agent/test_background_review_budget.py 7 passed in 0.69s
1 tests/agent/test_background_review_cache_parity.py 1 failed, 18 passed in 9.99s
0 tests/agent/test_background_review_cost_controls.py 10 passed in 0.93s
1 tests/agent/test_background_review_input_budget.py 2 failed, 7 passed in 5.24s
0 tests/agent/test_background_review_list_shapes.py 3 passed in 0.82s
1 tests/agent/test_background_review_mem0_remember.py 7 failed, 5 passed in 7.71s
0 tests/agent/test_background_review_memory_scope.py 10 passed in 3.44s
0 tests/agent/test_background_review_plugin_skip.py 4 passed in 2.86s
0 tests/agent/test_background_review_plugin_turn.py 6 passed in 3.25s
0 tests/agent/test_background_review.py 15 passed in 7.26s
0 tests/agent/test_background_review_routed_cache_ttl.py 3 passed in 2.46s
0 tests/agent/test_background_review_routed_effort.py 2 passed in 2.45s
0 tests/agent/test_background_review_secret_prompt.py 3 passed in 3.40s
2 tests/agent/test_background_review_session_tag.py 1 error in 0.38s
0 tests/agent/test_background_review_tool_call_guard.py 4 passed in 2.90s
0 tests/agent/test_background_review_usage.py 9 passed in 2.43s
1 tests/agent/test_coding_context.py 1 failed, 23 passed, 1 skipped, 8 warnings in 5.65s
0 tests/agent/test_context_references_inert.py 20 passed in 1.04s
0 tests/agent/test_context_references.py 33 passed in 2.48s
0 tests/agent/test_context_references_repo_filters.py 6 passed in 1.26s
0 tests/agent/test_context_refs_concurrent.py 1 passed in 0.62s
0 tests/agent/test_curator_activity.py 1 passed in 0.93s
0 tests/agent/test_curator_backup.py 27 passed in 3.02s
0 tests/agent/test_curator_classification.py 9 passed in 0.95s
0 tests/agent/test_curator_disk_accounting.py 2 passed in 2.38s
1 tests/agent/test_curator_ladder_prism_round1.py 3 failed, 6 passed in 3.26s
0 tests/agent/test_curator_llm_failed_turn.py 10 passed in 2.69s
1 tests/agent/test_curator.py 1 failed, 48 passed in 11.78s
0 tests/agent/test_curator_reports.py 2 passed in 0.92s
0 tests/agent/test_curator_rollback_staging.py 6 passed in 1.03s
0 tests/agent/test_curator_run_hygiene.py 2 passed in 1.73s
0 tests/agent/test_curator_shared_e2e.py 2 passed in 2.35s
0 tests/agent/test_curator_shared_git.py 4 passed in 0.91s
1 tests/agent/test_curator_shared_scope.py 7 failed, 29 passed in 4.00s
0 tests/agent/test_memory_context_dedupe.py 2 passed in 0.65s
0 tests/agent/test_memory_manager_fork_scope.py 4 passed in 1.04s
1 tests/agent/test_memory_manager_label.py 5 failed, 2 passed, 1 warning in 1.23s
0 tests/agent/test_memory_provider_caller_profile.py 21 passed in 4.22s
0 tests/agent/test_memory_provider_egress.py 2 passed in 0.71s
0 tests/agent/test_memory_provider_init.py 6 passed in 4.73s
1 tests/agent/test_memory_provider_instance_claim.py 1 failed, 11 passed, 2 skipped in 3.74s
0 tests/agent/test_memory_provider.py 67 passed in 4.41s
0 tests/agent/test_memory_provider_unavailable_warning.py 9 passed in 3.58s
1 tests/agent/test_memory_skill_scaffolding.py 1 failed, 12 passed in 1.11s
1 tests/agent/test_memory_sync_redaction.py 1 failed, 16 passed in 1.38s
1 tests/agent/test_memory_user_id.py 6 failed, 1 passed in 3.58s
0 tests/agent/test_plugin_context_references.py 8 passed in 0.68s
0 tests/agent/test_post_curator_run_hook.py 4 passed in 2.74s
1 tests/agent/test_prompt_builder.py 1 failed, 66 passed in 8.68s
1 tests/agent/test_skill_parse_cache.py 1 failed, 5 passed in 5.54s
1 tests/agent/test_skill_parse_disk_cache.py 1 failed, 15 passed in 18.38s
1 tests/agent/test_turn_finalizer_background_review_no_parent_failure.py 1 failed, 1 passed in 2.36s
2 tests/gateway/test_context_ref_expansion_runtime.py 1 error in 1.75s
2 tests/gateway/test_local_context_ref_turn_text.py 1 error in 1.45s
1 tests/gateway/test_local_refine_skips_memory_provider.py 1 error in 0.90s
1 tests/hermes_cli/test_curator_archive_prune.py 3 errors in 1.01s
1 tests/hermes_cli/test_curator_lock.py 5 errors in 1.04s
1 tests/hermes_cli/test_curator_pin_unmanaged.py 1 error in 0.93s
1 tests/hermes_cli/test_curator_pin_visibility.py 3 errors in 1.00s
1 tests/hermes_cli/test_curator_recent_run_notice.py 2 errors in 0.97s
1 tests/hermes_cli/test_curator_run.py 1 error in 0.93s
1 tests/hermes_cli/test_curator_status.py 1 error in 0.95s
1 tests/hermes_cli/test_curator_usage.py 2 errors in 0.96s
1 tests/hermes_cli/test_memory_provider_seams_hosted.py 14 errors in 1.32s
1 tests/hermes_cli/test_plugin_context_reference_reload.py 6 errors in 1.05s
1 tests/hermes_cli/test_web_memory_provider_setup_install.py 11 errors in 1.57s
1 tests/hermes_cli/test_web_memory_provider_storage.py 12 errors in 1.30s
1 tests/hermes_cli/test_web_memory_user_dir_provider.py 3 errors in 1.00s
0 tests/plugins/memory/test_memory_provider_warm_import.py 1 passed in 0.48s
0 tests/tools/test_skill_background_review_scan.py 24 passed in 12.74s
0 tests/tools/test_skill_improvements.py 16 passed in 2.96s
0 tests/tools/test_skill_manage_batch.py 11 passed in 8.25s
0 tests/tools/test_skill_manage_batch_resolve_once.py 6 passed in 4.69s
1 tests/tools/test_skill_manage_exec_refusal.py 15 failed in 2.57s
0 tests/tools/test_skill_manage_library_fallback.py 14 passed in 5.80s
0 tests/tools/test_skill_manager_create_shared.py 37 passed in 3.68s
0 tests/tools/test_skill_manager_index.py 7 passed in 4.19s
1 tests/tools/test_skill_manager_neardup.py 5 failed, 29 passed in 11.92s
0 tests/tools/test_skill_manager_remove_file_carries_content.py 15 passed in 8.71s
0 tests/tools/test_skill_manager_tool.py 98 passed in 18.06s
0 tests/tools/test_skill_manage_schema_diet.py 3 passed in 1.46s
2 tests/tools/test_skill_search.py 1 error in 0.87s
0 tests/tools/test_skills_tool_discovery_cache.py 2 passed in 1.48s
0 tests/tools/test_skills_tool_profile_scope.py 2 passed in 1.46s
0 tests/tools/test_skills_tool.py 55 passed in 7.87s
1 tests/tools/test_skills_tool_session_groups.py 5 errors in 1.62s
0 tests/tools/test_skill_usage_plugin_rows.py 1 passed in 2.07s
0 tests/tools/test_skill_usage.py 30 passed in 6.30s
0 tests/tools/test_skill_view_dedup.py 12 passed in 7.90s
0 tests/tools/test_skill_view_legacy_walk.py 9 passed in 1.72s
0 tests/tools/test_skill_view_traversal.py 8 passed in 1.62s
0 tests/tui_gateway/test_finalize_session_cancels_background_review.py 3 passed in 3.81s
0 tests/tui_gateway/test_session_interrupt_cancels_background_review.py 2 passed in 3.01s
--- rerun
0 tests/agent/test_background_review_cache_parity.py 19 passed in 7.08s
1 tests/agent/test_background_review_session_tag.py 1 failed, 1 passed in 1.37s
1 tests/agent/test_background_review_mem0_remember.py 7 failed, 5 passed in 8.31s
0 tests/agent/test_coding_context.py 24 passed, 1 skipped, 3 warnings in 11.16s
0 tests/agent/test_curator.py 49 passed in 12.04s
0 tests/agent/test_curator_shared_scope.py 36 passed in 4.06s
1 tests/agent/test_curator_ladder_prism_round1.py 1 failed, 8 passed in 3.78s
1 tests/agent/test_memory_manager_label.py 1 failed, 6 passed, 1 warning in 1.28s
0 tests/agent/test_memory_provider_instance_claim.py 12 passed, 2 skipped in 3.45s
0 tests/agent/test_memory_skill_scaffolding.py 13 passed in 0.97s
0 tests/agent/test_memory_sync_redaction.py 17 passed in 1.18s
0 tests/agent/test_memory_user_id.py 7 passed in 2.96s
0 tests/agent/test_skill_parse_cache.py 6 passed in 5.17s
0 tests/tools/test_skill_manage_exec_refusal.py 15 passed in 5.50s
1 tests/tools/test_skill_manager_neardup.py 5 failed, 29 passed in 11.45s
1 tests/tools/test_skills_tool_session_groups.py 2 failed, 3 passed in 1.82s
--- rest
2 plugins/memory/mem0/test_capture_drain.py 1 error in 0.40s
2 plugins/memory/mem0/test_capture_experience.py 1 error in 0.41s
2 plugins/memory/mem0/test_capture_pipeline.py 1 error in 0.35s
2 plugins/memory/mem0/test_capture_queue.py 1 error in 0.37s
2 plugins/memory/mem0/test_capture_retention.py 1 error in 0.37s
2 plugins/memory/mem0/test_capture_router.py 1 error in 0.43s
0 plugins/memory/mem0/test_gbrain_live_integration.py 6 skipped in 0.25s
1 plugins/memory/mem0/test_gbrain_recall.py 4 failed, 48 passed in 1.21s
0 plugins/memory/mem0/test_history_hint.py 41 passed in 0.33s
1 plugins/memory/mem0/test_qmd_retired.py 3 failed, 1 passed in 0.50s
1 tests/agent/subagents/test_delegate_cron_sync_fallback.py 1 failed in 4.62s
1 tests/agent/subagents/test_delegate_sibling_cache.py 9 failed, 2 passed in 14.23s
1 tests/agent/test_api_content_sidecar.py 10 failed, 22 passed in 47.50s
2 tests/agent/test_api_skill_hints.py 1 error in 0.75s
0 tests/agent/test_auto_load_warmup.py 1 passed in 1.52s
0 tests/agent/test_bot_chat_toolset_refresh.py 5 passed in 8.28s
0 tests/agent/test_bot_profile_prompt_isolation.py 6 passed in 0.69s
1 tests/agent/test_build_stage_clock.py 1 failed, 8 passed in 2.99s
0 tests/agent/test_builtin_memory_disabled_surface.py 19 passed in 3.01s
1 tests/agent/test_compaction_inflight_restatement_display.py 2 failed, 6 passed in 11.61s
0 tests/agent/test_compaction_prompt_rebuild.py 9 passed in 5.26s
1 tests/agent/test_compaction_voice_transcript.py 2 failed, 1 warning in 2.62s
0 tests/agent/test_compression_busy_steer_anchor.py 5 passed in 0.82s
```

## Run 2 (msa2-4), parked on the operator's order (Studio overloaded)

Files done: all 24, unchanged since run 1. Files left to resolve: none.
Done in this run: staged the merge again (fingerprint cfc9b604f4d8 matches), copied this branch's files in, ran the
scaffold (823 files filled) and `uv sync` with uv 0.13.5. Read the diff from the conflicted text to the resolved text
for the product and test files (part of tools/skills_tool.py and tools/skill_usage.py was cut from the output and not
read). Found nothing to change.
Tests run in this run: tests/agent/test_memory_provider.py, rc 0, 67 passed. Nothing else.

Left:
1. Test files that name the lane's modules: 418 by a search for the dotted module names, plus 12 that only run 1's list
   had. Run 1 has a result for 116 files. The other files have not run and the reds in "rest" are not triaged.
2. For each red, compare with the same file on the base 3307790714c3 and with the other lanes' branches laid over the scaffold.
3. The pre-push checks pasted in the ledger, then lane-22.md and lane-22.json, then ONE commit on 3307790714c3 as parity/s3/lane-22.

Host note: on msa2-4 the test gate waited its full 300 s (admission saturated on memory) before a 4 s test. At that rate
the remaining files do not fit in a run; use a host with free memory.

Runner used (tree, test file, log folder):

```
#!/bin/bash
# one.sh <tree> <testfile> : one gated, hermetic single-file run
T="$1"; F="$2"; H=$(mktemp -d /Volumes/fleet-scratch/workspaces/default/t_7d0240b4/w/home.XXXXXX)
cd "$T" || exit 9
O=$(TEST_GATE_NO_CACHE=1 timeout 600 /home/ace/.hermes/scripts/test-gate --local env -u HERMES_HOME -u HERMES_KANBAN_TASK -u HERMES_KANBAN_DB -u HERMES_KANBAN_WORKSPACE -u HERMES_KANBAN_BOARD -u HERMES_KANBAN_RUN_ID -u HERMES_KANBAN_EXIT_FILE HOME="$H" TZ=UTC "$T/.venv/bin/python" -m pytest -q -p no:cacheprovider --tb=short "$F" 2>&1); rc=$?
N=$(echo "$F" | tr '/' '_'); mkdir -p "$3"; printf '%s\n' "$O" > "$3/$N.log"
echo "$rc $F $(printf '%s\n' "$O" | grep -E '^(=+ )?[0-9]+ (passed|failed|skipped|error|xfailed|deselected)|no tests ran' | tail -1)"
rm -rf -- "$H"
```
