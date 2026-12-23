# Lane 22 (memory-skills), card t_7d0240b4

All 24 files are resolved. There are 14 extra edits in files no lane owns. The commit is not buildable alone.
Staged-merge fingerprint: cfc9b604f4d8, matched in runs 1 and 2. Run 3 changed no product or test file; it re-ran the checks, looked at the other lanes' branches and wrote this ledger.

## Files

| File | Choice and why | Residual risk |
|---|---|---|
| agent/prompt_builder.py | both: upstream boot warm-up and `prepared` header, feeding the fork parse cache (memory and disk). The cache keeps descriptions at 1024 characters and clips on read, because upstream added skills.index_desc_limit | disk cache entries of an older shape; the parser fingerprint covers it |
| agent/background_review.py | both: upstream media, voice effort and skip_skills veto; fork exit fence, live-fork registry, cache tags per fork, mem0_remember clause, no compaction on the fork, 30 iterations with a warning | compaction off has no test |
| agent/memory_manager.py | both: upstream fork suppression, session history, cron retention and urls=; fork turn handles, idle worker retirement, reindex after init, harness-metadata strip, card masking | the redact_for_egress keywords depend on lane 13 |
| tools/skill_manager_batch.py | both: upstream claims, provider refusal and rollback by target; fork single resolve of the dirs, op pins and the clobber guard keyed on the resolved dir | an op that raises now also rolls back its existing target; no test |
| tests/tools/test_skill_manager_tool.py | union; patches point at tools.skills_tool.SKILLS_DIR | none known |
| tools/skill_manager_tool.py | upstream structure; SKILLS_DIR and _skills_dir are gone (now tools.skills_tool). Fork shared-tree create, justification, library writes and exec-tier refusal are back in. HERMES_HOME stays for the shared-skills root only | the target lock also covers unmounted library skills; no test |
| agent/memory_caller_scope.py | upstream text, with the fork notes on single-profile refusal and the webui wrap point | none known |
| agent/memory_context.py | upstream: sanitize_context and its patterns come from session_rules.turns. The fork note text (`untrusted reference data`) stays | needs the lane 33 FOLLOWUP |
| tests/agent/test_memory_provider.py | union, minus unchanged cases that upstream removed in bulk | none known |
| tools/skills_tool.py | upstream per-root cached rows; fork _body_description, _redirect_to and _view_ambiguous, session skill groups, read-only library view and the placement gate | tools/skill_search.py against with_paths has not run |
| agent/coding_context.py | upstream probe plus the fork --no-optional-locks | none known |
| agent/context_references.py | upstream hardened argv plus the fork GIT_OPTIONAL_LOCKS=0 | no test |
| agent/curator.py | upstream review prompt; fork fleet windows, harness manifests, shared scope, split pass and on-disk rename inventory | none known |
| agent/memory_provider.py | upstream: ctx_bound is now an alias of hermes_scope.carry; fork docs for turn_handle | none known |
| agent/system_prompt.py | upstream tiers; fork compact subagent index, stage clock, prefix log and static split. The compact-index config read now uses agent.subagents.config (the old import failed inside an except) | if that module moves, the default (on) is used without an error |
| hermes_cli/subcommands/memory.py | help text names mem0 as the only bundled provider (R3-4) | none |
| plugins/memory/__init__.py | upstream loader inside the fork import lock | the lock has no direct test |
| tests/agent/test_memory_skill_scaffolding.py | union | none known |
| tests/agent/test_memory_sync_redaction.py | union; phone numbers pass (slice 1 ruling 4) | none known |
| tests/agent/test_memory_user_id.py | union, minus unchanged cases that upstream removed | needs the lane 50 FOLLOWUP |
| tests/agent/test_prompt_builder.py | union, minus unchanged cases that upstream removed | one test waits for lane 50 |
| tests/tools/test_skill_improvements.py | upstream layout, SKILLS_DIR patch repointed | none known |
| tools/skill_usage.py | upstream plugin rows and sort; the fork create metrics stay below | none known |
| tools/skills_hub_github.py | upstream (the quick frontmatter parser is gone); fork gh-shim skip stays | no test of this call site |

## Extra edits

- agent/curator_shared.py: build_subprocess_env now comes from terminal_backends.local (the old module is a stub)
- agent/skill_utils.py: get_curator_include_shared_dirs and get_curator_shared_dirs called _load_raw_config, which upstream removed (NameError); now _load_skill_config
- tests/agent/test_background_review_cache_parity.py: refresh_agent_mcp_tools is imported from agent.tool_snapshot
- tests/agent/test_background_review_plugin_skip.py: one new test: a skip_skills veto keeps the mem0 clause
- tests/agent/test_background_review_session_tag.py: propagate_context_to_thread is imported from tools.context
- tests/agent/test_memory_provider_instance_claim.py: the stub agent gains _emit_notice, which upstream init calls
- tests/agent/test_skill_parse_cache.py: the broken-signature test also stubs the manifest walk; one new test for skills.index_desc_limit
- tests/tools/test_skill_manage_exec_refusal.py: patches and imports repointed to tools.skills_tool.SKILLS_DIR and, where used, approval.write_approval
- tests/tools/test_skill_manage_library_fallback.py: patches and imports repointed to tools.skills_tool.SKILLS_DIR and, where used, approval.write_approval
- tests/tools/test_skill_manager_create_shared.py: patches and imports repointed to tools.skills_tool.SKILLS_DIR and, where used, approval.write_approval
- tests/tools/test_skill_manager_index.py: patches and imports repointed to tools.skills_tool.SKILLS_DIR and, where used, approval.write_approval
- tests/tools/test_skill_manager_neardup.py: patches and imports repointed to tools.skills_tool.SKILLS_DIR and, where used, approval.write_approval
- tests/tools/test_skill_manager_remove_file_carries_content.py: patches and imports repointed to tools.skills_tool.SKILLS_DIR and, where used, approval.write_approval
- tests/tools/test_skills_tool_session_groups.py: the call to the removed _raw_config_cache_clear is dropped

None of these files is in the diff of another s3 lane branch pushed by 02:30 PST.

## Moved names and call signatures

- `_INTERNAL_NOTE_RE`, `_INTERNAL_CONTEXT_RE`, `_FENCE_TAG_RE`, `sanitize_context`: now in session_rules/turns.py. agent/memory_context.py imports sanitize_context, so old callers still work.
- `STEER_MARKER_OPEN`, `STEER_MARKER_CLOSE`: now in session_rules/turns.py; agent/prompt_builder.py imports both.
- `_restore_snapshot`: replaced by `_restore_existing` (upstream bd46a3a9f61). Nothing else calls the old name.
- `SKILLS_DIR`, `_skills_dir` of tools/skill_manager_tool.py: now in tools/skills_tool.py.
- `_load_raw_config` and its cache in agent/skill_utils.py: replaced by `_load_skill_config`.
- `_is_under` in agent/context_references.py and `_parse_frontmatter_quick` in tools/skills_hub_github.py: removed by upstream, no caller left.
- hermes_cli/web_routers/skills.py:497 passes `justification` to `_create_skill`: accepted.
- tools/skill_search.py:386 passes `with_paths` to `find_all_skills`: accepted. Read only, not run.
- All seven names that clean files import from this lane's files are present.

Registry features: the lane table lists none.

## FOLLOWUP

OPEN means an edit is still needed. KEEP means this lane depends on something the other lane must not lose; I read the named branch for the name, not its behaviour.

- FOLLOWUP (OPEN): session_rules/turns.py (lane 33), _INTERNAL_NOTE_RE: replace `authoritative reference data[^\]]*` with `(?:authoritative|untrusted) reference data[^\]]*` in the pattern. Our recalled-memory note says `untrusted reference data`, so without this sanitize_context does not strip it. Not in parity/s3/lane-33-wip 3da3d6d7b797. Test: tests/agent/test_memory_manager_label.py
- FOLLOWUP (OPEN): plugins/memory/mem0/__init__.py (lane 50), import of DaemonThreadPoolExecutor: import it from agent.daemon_pool, not tools.daemon_pool. Lane 50 had pushed no branch when I looked. Test: tests/agent/test_memory_user_id.py
- FOLLOWUP (KEEP): agent/redact.py (lane 13), redact_for_egress, register_credential_redaction_value: keep the signature redact_for_egress(text, *, urls=False, keep_phone_numbers=False); agent/memory_manager.py passes both keywords. mem0 imports register_credential_redaction_value. Signature is there on parity/s3/lane-13-wip 3b11e6aed40f. Test: tests/agent/test_memory_sync_redaction.py
- FOLLOWUP (KEEP): gateway/session_context.py (lane 34), resolve_current_session_id: keep the function. tools/skills_tool.py swallows the ImportError, so losing it stops session skill groups with no error. Present on parity/s3/lane-34-wip ec327fa3f83e. Test: tests/tools/test_skills_tool_session_groups.py
- FOLLOWUP (KEEP): hermes_cli/_subprocess_compat.py (lane 11), bounded_git_probe: keep GIT_OPTIONAL_LOCKS=0 in the probe env. The name is present on parity/s3/lane-11-wip 0fb5b383c5eb. Test: tests/agent/test_coding_context.py
- FOLLOWUP (KEEP): hermes_cli/profiles.py (lane 11), profile export ignore filter: still leave out the root file .skill_parse_cache.json. Present on parity/s3/lane-11-wip 0fb5b383c5eb. Test: tests/agent/test_skill_parse_disk_cache.py
- FOLLOWUP (KEEP): tools/context.py (lane 45), propagate_context_to_thread: carry the thread-local log session id (hermes_logging._session_context.session_id) to the worker, as tools/thread_context.py did. Helpers present on parity/s3/lane-45-wip 2cccce838676. Test: tests/agent/test_background_review_session_tag.py
- FOLLOWUP (KEEP): tools/toolsets.py (lane 45), _HERMES_CORE_TOOLS: mem0_remember stays in the core tools. Present on parity/s3/lane-45-wip 2cccce838676. Test: tests/agent/test_background_review_mem0_remember.py
- FOLLOWUP (KEEP): hermes_cli/config_defaults.py (lane 03), curator defaults: stale_after_days 60 and archive_after_days 120. Present on parity/s3/lane-03-wip f4c7a03c341c. Test: tests/agent/test_curator_ladder_prism_round1.py
- FOLLOWUP (KEEP): approval/write_approval.py (lane 13), _create_preview, skill_pending_diff: the staged create preview. Present on parity/s3/lane-13-wip 3b11e6aed40f. Test: tests/tools/test_skill_manager_neardup.py

## OPERATOR-DECISION

None.

## Fork behaviour and its test

I matched each behaviour to a test by the names the test uses. I did not remove the behaviour to see the test fail.

| Behaviour | Test | Result |
|---|---|---|
| exit fence, abandoned review recorded | tests/cli/test_cli_exit_abandoned_review_blackbox.py | not run |
| mem0_remember in reviews | tests/agent/test_background_review_mem0_remember.py; test_background_review_plugin_skip.py (veto case) | first red (lane 45), second green |
| iteration ceiling warning | tests/agent/test_background_review_budget.py | green |
| one cache tag per live fork | tests/agent/test_review_fork_cache_scope.py | not run |
| bridge route suffix | tests/run_agent/test_background_review_bridge_routing.py | not run |
| log session tag | tests/agent/test_background_review_session_tag.py | red (lane 45) |
| harness-metadata strip | tests/agent/test_memory_skill_scaffolding.py | green |
| phone numbers pass, keys masked | tests/agent/test_memory_sync_redaction.py | green |
| card numbers masked, turn_handle | tests/agent/test_redact_cards_memory.py | not run |
| reindex after init, idle worker, turn_user_at, spill default | tests/agent/test_memory_provider.py | green |
| instance refusal | tests/agent/test_memory_provider_instance_claim.py | green |
| untrusted memory note | tests/agent/test_memory_manager_label.py | red (lanes 33, 23) |
| fleet curator windows | tests/agent/test_curator_ladder_prism_round1.py | red (lane 03) |
| harness manifests, archive log | tests/agent/test_curator.py | green |
| shared curator scope, split pass | tests/agent/test_curator_shared_scope.py | green |
| on-disk rename inventory | tests/agent/test_curator_classification.py | green |
| skill parse cache, memory and disk | tests/agent/test_skill_parse_cache.py; test_skill_parse_disk_cache.py | first green, second 1 red (lane 11) |
| compact subagent index | tests/agent/test_subagent_compact_skills.py | not run |
| stage clock | tests/agent/test_build_stage_clock.py | 1 red, not triaged |
| prefix log | tests/agent/test_system_prompt.py | not run |
| static split | tests/agent/test_runtime_session_store_fork_fields.py | not run |
| shared create | tests/tools/test_skill_manager_create_shared.py | green |
| justification | tests/tools/test_skill_manager_neardup.py | 5 red (lane 13) |
| exec-tier refusal | tests/tools/test_skill_manage_exec_refusal.py | green |
| library writes | tests/tools/test_skill_manage_library_fallback.py | green |
| batch resolves once | tests/tools/test_skill_manage_batch_resolve_once.py | green |
| remove_file carries content | tests/tools/test_skill_manager_remove_file_carries_content.py | green |
| session skill groups | tests/tools/test_skills_tool_session_groups.py | 2 red (lane 34) |
| placement gate | tests/hermes_cli/test_kanban_placement_failfast.py | not run |
| status probe never locks the index | tests/agent/test_coding_context.py | green |

- NO-GUARD: agent/background_review.py: compression stays off on the review fork.
- NO-GUARD: agent/context_references.py: GIT_OPTIONAL_LOCKS=0 on the git reference probe.
- NO-GUARD: agent/system_prompt.py: the compact_skill_index config switch is named in no test.
- NO-GUARD: plugins/memory/__init__.py: _LOAD_LOCK around the provider import (only the context-engine twin has a race test).
- NO-GUARD: tools/skills_hub_github.py: the gh-shim skip at this call site (gh_is_shim_fronted itself is tested in tests/hermes_cli/test_gh_shim.py).
- NO-GUARD: tools/skill_manager_batch.py: rollback of the existing target of an op that raises.
- NO-GUARD: tools/skill_manager_tool.py: the target lock over unmounted library skills.
- NO-GUARD: tools/skill_usage.py: no test names _is_curator_read.

## Checks (run 3, on the files in this commit)

Python 3.14.4. Every file is Python and compiles; the lane has no data files. pyflakes finds no undefined name.
Fork-new and upstream-new count names one side added that are missing here. Dropped counts are base names that one side removed and we follow.

| File | Markers | Fork-new lost | Upstream-new lost | Dropped with upstream | Dropped with fork | Duplicate names |
|---|---|---|---|---|---|---|
| agent/background_review.py | 0 | 0 | 0 | 0 | 0 | 0 |
| agent/coding_context.py | 0 | 0 | 0 | 0 | 0 | 0 |
| agent/context_references.py | 0 | 0 | 0 | 1 | 0 | 0 |
| agent/curator.py | 0 | 0 | 0 | 0 | 0 | 0 |
| agent/curator_shared.py | 0 | 0 | 0 | 0 | 0 | 0 |
| agent/memory_caller_scope.py | 0 | 0 | 0 | 0 | 0 | 0 |
| agent/memory_context.py | 0 | 0 | 0 | 4 | 0 | 0 |
| agent/memory_manager.py | 0 | 0 | 0 | 0 | 1 | 0 |
| agent/memory_provider.py | 0 | 0 | 0 | 1 | 0 | 0 |
| agent/prompt_builder.py | 0 | 0 | 0 | 2 | 0 | 0 |
| agent/skill_utils.py | 0 | 0 | 0 | 5 | 0 | 0 |
| agent/system_prompt.py | 0 | 0 | 0 | 0 | 0 | 0 |
| hermes_cli/subcommands/memory.py | 0 | 0 | 0 | 0 | 0 | 0 |
| plugins/memory/__init__.py | 0 | 0 | 0 | 0 | 0 | 0 |
| tests/agent/test_background_review_cache_parity.py | 0 | 0 | 0 | 0 | 0 | 0 |
| tests/agent/test_background_review_plugin_skip.py | 0 | 0 | 0 | 0 | 0 | 0 |
| tests/agent/test_background_review_session_tag.py | 0 | 0 | 0 | 0 | 0 | 0 |
| tests/agent/test_memory_provider.py | 0 | 0 | 0 | 15 | 0 | 0 |
| tests/agent/test_memory_provider_instance_claim.py | 0 | 0 | 0 | 0 | 0 | 0 |
| tests/agent/test_memory_skill_scaffolding.py | 0 | 0 | 0 | 0 | 0 | 0 |
| tests/agent/test_memory_sync_redaction.py | 0 | 0 | 0 | 0 | 0 | 0 |
| tests/agent/test_memory_user_id.py | 0 | 0 | 0 | 2 | 0 | 0 |
| tests/agent/test_prompt_builder.py | 0 | 0 | 0 | 14 | 0 | 0 |
| tests/agent/test_skill_parse_cache.py | 0 | 0 | 0 | 0 | 0 | 0 |
| tests/tools/test_skill_improvements.py | 0 | 0 | 0 | 0 | 0 | 0 |
| tests/tools/test_skill_manage_exec_refusal.py | 0 | 0 | 0 | 0 | 0 | 0 |
| tests/tools/test_skill_manage_library_fallback.py | 0 | 0 | 0 | 0 | 0 | 0 |
| tests/tools/test_skill_manager_create_shared.py | 0 | 0 | 0 | 0 | 0 | 0 |
| tests/tools/test_skill_manager_index.py | 0 | 0 | 0 | 0 | 0 | 0 |
| tests/tools/test_skill_manager_neardup.py | 0 | 0 | 0 | 0 | 0 | 0 |
| tests/tools/test_skill_manager_remove_file_carries_content.py | 0 | 0 | 0 | 0 | 0 | 0 |
| tests/tools/test_skill_manager_tool.py | 0 | 0 | 0 | 0 | 0 | 0 |
| tests/tools/test_skills_tool_session_groups.py | 0 | 0 | 0 | 0 | 0 | 0 |
| tools/skill_manager_batch.py | 0 | 0 | 0 | 1 | 0 | 0 |
| tools/skill_manager_tool.py | 0 | 0 | 0 | 3 | 0 | 0 |
| tools/skill_usage.py | 0 | 0 | 0 | 0 | 0 | 0 |
| tools/skills_hub_github.py | 0 | 0 | 0 | 1 | 0 | 0 |
| tools/skills_tool.py | 0 | 0 | 0 | 0 | 0 | 0 |

The one name dropped with the fork is the attribute form of MemoryManager._strip_skill_scaffolding; the fork has it as a method.

## Tests

Run 1 (gpu-box) and run 2 (msa2-4), scaffold tree, one file at a time through the test gate. 116 files have a result: 74 green, 42 not green. Run 3 ran none: the operator's 01:20 ruling leaves the rest to the repair wave.
The rerun tree also held stand-ins for the open lines of lanes 33, 50 and 11, which are not in this commit. So a green on test_memory_user_id.py or test_coding_context.py needs those lines.
No red was compared with the base 3307790714c3.

| Test file | rc | Last result | Class of a red |
|---|---|---|---|
| plugins/memory/mem0/test_capture_drain.py | 2 | 1 error in 0.40s | not triaged (stopped by the operator) |
| plugins/memory/mem0/test_capture_experience.py | 2 | 1 error in 0.41s | not triaged (stopped by the operator) |
| plugins/memory/mem0/test_capture_pipeline.py | 2 | 1 error in 0.35s | not triaged (stopped by the operator) |
| plugins/memory/mem0/test_capture_queue.py | 2 | 1 error in 0.37s | not triaged (stopped by the operator) |
| plugins/memory/mem0/test_capture_retention.py | 2 | 1 error in 0.37s | not triaged (stopped by the operator) |
| plugins/memory/mem0/test_capture_router.py | 2 | 1 error in 0.43s | not triaged (stopped by the operator) |
| plugins/memory/mem0/test_gbrain_live_integration.py | 0 | 6 skipped in 0.25s |  |
| plugins/memory/mem0/test_gbrain_recall.py | 1 | 4 failed, 48 passed in 1.21s | not triaged (stopped by the operator) |
| plugins/memory/mem0/test_history_hint.py | 0 | 41 passed in 0.33s |  |
| plugins/memory/mem0/test_qmd_retired.py | 1 | 3 failed, 1 passed in 0.50s | not triaged (stopped by the operator) |
| tests/agent/subagents/test_delegate_cron_sync_fallback.py | 1 | 1 failed in 4.62s | not triaged (stopped by the operator) |
| tests/agent/subagents/test_delegate_sibling_cache.py | 1 | 9 failed, 2 passed in 14.23s | not triaged (stopped by the operator) |
| tests/agent/test_api_content_sidecar.py | 1 | 10 failed, 22 passed in 47.50s | not triaged (stopped by the operator) |
| tests/agent/test_api_skill_hints.py | 2 | 1 error in 0.75s | not triaged (stopped by the operator) |
| tests/agent/test_auto_load_warmup.py | 0 | 1 passed in 1.52s |  |
| tests/agent/test_background_review.py | 0 | 15 passed in 7.26s |  |
| tests/agent/test_background_review_budget.py | 0 | 7 passed in 0.69s |  |
| tests/agent/test_background_review_cache_parity.py | 0 | 19 passed in 7.08s |  |
| tests/agent/test_background_review_cost_controls.py | 0 | 10 passed in 0.93s |  |
| tests/agent/test_background_review_input_budget.py | 1 | 2 failed, 7 passed in 5.24s | BLOCKED-BY lane 31 (agent/message_sanitization.py) |
| tests/agent/test_background_review_list_shapes.py | 0 | 3 passed in 0.82s |  |
| tests/agent/test_background_review_mem0_remember.py | 1 | 7 failed, 5 passed in 8.31s | BLOCKED-BY lane 45 (mem0_remember in tools/toolsets.py; present on its wip branch) |
| tests/agent/test_background_review_memory_scope.py | 0 | 10 passed in 3.44s |  |
| tests/agent/test_background_review_plugin_skip.py | 0 | 5 passed |  |
| tests/agent/test_background_review_plugin_turn.py | 0 | 6 passed in 3.25s |  |
| tests/agent/test_background_review_routed_cache_ttl.py | 0 | 3 passed in 2.46s |  |
| tests/agent/test_background_review_routed_effort.py | 0 | 2 passed in 2.45s |  |
| tests/agent/test_background_review_secret_prompt.py | 0 | 3 passed in 3.40s |  |
| tests/agent/test_background_review_session_tag.py | 1 | 1 failed, 1 passed in 1.37s | BLOCKED-BY lane 45 (tools/context.py; present on its wip branch) |
| tests/agent/test_background_review_tool_call_guard.py | 0 | 4 passed in 2.90s |  |
| tests/agent/test_background_review_usage.py | 0 | 9 passed in 2.43s |  |
| tests/agent/test_bot_chat_toolset_refresh.py | 0 | 5 passed in 8.28s |  |
| tests/agent/test_bot_profile_prompt_isolation.py | 0 | 6 passed in 0.69s |  |
| tests/agent/test_build_stage_clock.py | 1 | 1 failed, 8 passed in 2.99s | not triaged (stopped by the operator) |
| tests/agent/test_builtin_memory_disabled_surface.py | 0 | 19 passed in 3.01s |  |
| tests/agent/test_coding_context.py | 0 | 24 passed, 1 skipped, 3 warnings in 11.16s |  |
| tests/agent/test_compaction_inflight_restatement_display.py | 1 | 2 failed, 6 passed in 11.61s | not triaged (stopped by the operator) |
| tests/agent/test_compaction_prompt_rebuild.py | 0 | 9 passed in 5.26s |  |
| tests/agent/test_compaction_voice_transcript.py | 1 | 2 failed, 1 warning in 2.62s | not triaged (stopped by the operator) |
| tests/agent/test_compression_busy_steer_anchor.py | 0 | 5 passed in 0.82s |  |
| tests/agent/test_context_references.py | 0 | 33 passed in 2.48s |  |
| tests/agent/test_context_references_inert.py | 0 | 20 passed in 1.04s |  |
| tests/agent/test_context_references_repo_filters.py | 0 | 6 passed in 1.26s |  |
| tests/agent/test_context_refs_concurrent.py | 0 | 1 passed in 0.62s |  |
| tests/agent/test_curator.py | 0 | 49 passed in 12.04s |  |
| tests/agent/test_curator_activity.py | 0 | 1 passed in 0.93s |  |
| tests/agent/test_curator_backup.py | 0 | 27 passed in 3.02s |  |
| tests/agent/test_curator_classification.py | 0 | 9 passed in 0.95s |  |
| tests/agent/test_curator_disk_accounting.py | 0 | 2 passed in 2.38s |  |
| tests/agent/test_curator_ladder_prism_round1.py | 1 | 1 failed, 8 passed in 3.78s | BLOCKED-BY lane 03 (curator ages 60/120; present on its wip branch) |
| tests/agent/test_curator_llm_failed_turn.py | 0 | 10 passed in 2.69s |  |
| tests/agent/test_curator_reports.py | 0 | 2 passed in 0.92s |  |
| tests/agent/test_curator_rollback_staging.py | 0 | 6 passed in 1.03s |  |
| tests/agent/test_curator_run_hygiene.py | 0 | 2 passed in 1.73s |  |
| tests/agent/test_curator_shared_e2e.py | 0 | 2 passed in 2.35s |  |
| tests/agent/test_curator_shared_git.py | 0 | 4 passed in 0.91s |  |
| tests/agent/test_curator_shared_scope.py | 0 | 36 passed in 4.06s |  |
| tests/agent/test_memory_context_dedupe.py | 0 | 2 passed in 0.65s |  |
| tests/agent/test_memory_manager_fork_scope.py | 0 | 4 passed in 1.04s |  |
| tests/agent/test_memory_manager_label.py | 1 | 1 failed, 6 passed, 1 warning in 1.28s | 1 red left with the lane 33 line stood in: SessionDB.replace_messages, lane 23. Without that line 5 are red |
| tests/agent/test_memory_provider.py | 0 | 67 passed in 4.41s |  |
| tests/agent/test_memory_provider_caller_profile.py | 0 | 21 passed in 4.22s |  |
| tests/agent/test_memory_provider_egress.py | 0 | 2 passed in 0.71s |  |
| tests/agent/test_memory_provider_init.py | 0 | 6 passed in 4.73s |  |
| tests/agent/test_memory_provider_instance_claim.py | 0 | 12 passed, 2 skipped in 3.45s |  |
| tests/agent/test_memory_provider_unavailable_warning.py | 0 | 9 passed in 3.58s |  |
| tests/agent/test_memory_skill_scaffolding.py | 0 | 13 passed in 0.97s |  |
| tests/agent/test_memory_sync_redaction.py | 0 | 17 passed in 1.18s |  |
| tests/agent/test_memory_user_id.py | 0 | 7 passed in 2.96s |  |
| tests/agent/test_plugin_context_references.py | 0 | 8 passed in 0.68s |  |
| tests/agent/test_post_curator_run_hook.py | 0 | 4 passed in 2.74s |  |
| tests/agent/test_prompt_builder.py | 1 | 1 failed, 66 passed in 8.68s | BLOCKED-BY lane 50 (hermes_cli/kanban_worker_hosts.py import) |
| tests/agent/test_skill_parse_cache.py | 0 | 7 passed |  |
| tests/agent/test_skill_parse_disk_cache.py | 1 | 1 failed, 15 passed in 18.38s | BLOCKED-BY lane 11 (hermes_cli/profiles.py export filter; present on its wip branch) |
| tests/agent/test_turn_finalizer_background_review_no_parent_failure.py | 1 | 1 failed, 1 passed in 2.36s | BLOCKED-BY lane 38 (agent/turn_finalizer.py; cause inferred, not traced) |
| tests/gateway/test_context_ref_expansion_runtime.py | 2 | 1 error in 1.75s | does not collect; not read |
| tests/gateway/test_local_context_ref_turn_text.py | 2 | 1 error in 1.45s | BLOCKED-BY lane 32 (gateway/run_config_loaders.py) |
| tests/gateway/test_local_refine_skips_memory_provider.py | 1 | 1 error in 0.90s | BLOCKED-BY lanes 02 and 21 (tests/conftest.py, kanban_db) |
| tests/hermes_cli/test_curator_archive_prune.py | 1 | 3 errors in 1.01s | not triaged; every test errors in setup, as in test_curator_lock.py |
| tests/hermes_cli/test_curator_lock.py | 1 | 5 errors in 1.04s | BLOCKED-BY lanes 02 and 21 (tests/conftest.py, kanban_db) |
| tests/hermes_cli/test_curator_pin_unmanaged.py | 1 | 1 error in 0.93s | not triaged; every test errors in setup, as in test_curator_lock.py |
| tests/hermes_cli/test_curator_pin_visibility.py | 1 | 3 errors in 1.00s | not triaged; every test errors in setup, as in test_curator_lock.py |
| tests/hermes_cli/test_curator_recent_run_notice.py | 1 | 2 errors in 0.97s | not triaged; every test errors in setup, as in test_curator_lock.py |
| tests/hermes_cli/test_curator_run.py | 1 | 1 error in 0.93s | not triaged; every test errors in setup, as in test_curator_lock.py |
| tests/hermes_cli/test_curator_status.py | 1 | 1 error in 0.95s | not triaged; every test errors in setup, as in test_curator_lock.py |
| tests/hermes_cli/test_curator_usage.py | 1 | 2 errors in 0.96s | not triaged; every test errors in setup, as in test_curator_lock.py |
| tests/hermes_cli/test_memory_provider_seams_hosted.py | 1 | 14 errors in 1.32s | not triaged; every test errors in setup, as in test_curator_lock.py |
| tests/hermes_cli/test_plugin_context_reference_reload.py | 1 | 6 errors in 1.05s | not triaged; every test errors in setup, as in test_curator_lock.py |
| tests/hermes_cli/test_web_memory_provider_setup_install.py | 1 | 11 errors in 1.57s | not triaged; every test errors in setup, as in test_curator_lock.py |
| tests/hermes_cli/test_web_memory_provider_storage.py | 1 | 12 errors in 1.30s | not triaged; every test errors in setup, as in test_curator_lock.py |
| tests/hermes_cli/test_web_memory_user_dir_provider.py | 1 | 3 errors in 1.00s | not triaged; every test errors in setup, as in test_curator_lock.py |
| tests/plugins/memory/test_memory_provider_warm_import.py | 0 | 1 passed in 0.48s |  |
| tests/tools/test_skill_background_review_scan.py | 0 | 24 passed in 12.74s |  |
| tests/tools/test_skill_improvements.py | 0 | 16 passed in 2.96s |  |
| tests/tools/test_skill_manage_batch.py | 0 | 11 passed in 8.25s |  |
| tests/tools/test_skill_manage_batch_resolve_once.py | 0 | 6 passed in 4.69s |  |
| tests/tools/test_skill_manage_exec_refusal.py | 0 | 15 passed in 5.50s |  |
| tests/tools/test_skill_manage_library_fallback.py | 0 | 14 passed in 5.80s |  |
| tests/tools/test_skill_manage_schema_diet.py | 0 | 3 passed in 1.46s |  |
| tests/tools/test_skill_manager_create_shared.py | 0 | 37 passed in 3.68s |  |
| tests/tools/test_skill_manager_index.py | 0 | 7 passed in 4.19s |  |
| tests/tools/test_skill_manager_neardup.py | 1 | 5 failed, 29 passed in 11.45s | BLOCKED-BY lane 13 (_create_preview; present on its wip branch) |
| tests/tools/test_skill_manager_remove_file_carries_content.py | 0 | 15 passed in 8.71s |  |
| tests/tools/test_skill_manager_tool.py | 0 | 98 passed in 18.06s |  |
| tests/tools/test_skill_search.py | 2 | 1 error in 0.87s | does not collect: BLOCKED-BY lane 28 (agent/turn_context.py) |
| tests/tools/test_skill_usage.py | 0 | 30 passed in 6.30s |  |
| tests/tools/test_skill_usage_plugin_rows.py | 0 | 1 passed in 2.07s |  |
| tests/tools/test_skill_view_dedup.py | 0 | 12 passed in 7.90s |  |
| tests/tools/test_skill_view_legacy_walk.py | 0 | 9 passed in 1.72s |  |
| tests/tools/test_skill_view_traversal.py | 0 | 8 passed in 1.62s |  |
| tests/tools/test_skills_tool.py | 0 | 55 passed in 7.87s |  |
| tests/tools/test_skills_tool_discovery_cache.py | 0 | 2 passed in 1.48s |  |
| tests/tools/test_skills_tool_profile_scope.py | 0 | 2 passed in 1.46s |  |
| tests/tools/test_skills_tool_session_groups.py | 1 | 2 failed, 3 passed in 1.82s | BLOCKED-BY lane 34 (resolve_current_session_id; present on its wip branch) |
| tests/tui_gateway/test_finalize_session_cancels_background_review.py | 0 | 3 passed in 3.81s |  |
| tests/tui_gateway/test_session_interrupt_cancels_background_review.py | 0 | 2 passed in 3.01s |  |

### Not run

332 more test files name a module of this lane or of its extra edits. Not run: other lanes' files are still conflicted, and the operator stopped the test pass.

- tests/agent/test_compression_concurrent_fork.py
- tests/agent/test_compression_persistence.py
- tests/agent/test_context_breakdown.py
- tests/agent/test_context_display_provenance.py
- tests/agent/test_context_file_sources.py
- tests/agent/test_credits_cold_start.py
- tests/agent/test_external_skills.py
- tests/agent/test_external_skills_dirs_cache.py
- tests/agent/test_file_safety_case_insensitive.py
- tests/agent/test_fork_memory_under_checkpoint_gate.py
- tests/agent/test_history_injection_turn_bound.py
- tests/agent/test_inline_tool_executors_memory_args.py
- tests/agent/test_learning_graph.py
- tests/agent/test_learning_mutations.py
- tests/agent/test_live_db_preview_locks.py
- tests/agent/test_long_lived_cache_bounds.py
- tests/agent/test_memory_async_sync.py
- tests/agent/test_memory_boundary_commit.py
- tests/agent/test_memory_cron_silent_run.py
- tests/agent/test_memory_recall_indicator.py
- tests/agent/test_memory_session_switch.py
- tests/agent/test_memory_stalled_background_call.py
- tests/agent/test_memory_write_bridge.py
- tests/agent/test_native_preflight_estimate.py
- tests/agent/test_nt_namespace_guard.py
- tests/agent/test_oneshot_footprint.py
- tests/agent/test_oneshot_interactive_surface.py
- tests/agent/test_persistent_reasoning.py
- tests/agent/test_platform_hint_overrides.py
- tests/agent/test_plugin_prompt_sections.py
- tests/agent/test_plugin_session_fork.py
- tests/agent/test_plugin_session_fork_budget_ceiling.py
- tests/agent/test_plugin_session_fork_routes.py
- tests/agent/test_plugin_session_fork_tool_search.py
- tests/agent/test_pre_api_steer_drain_turn_bound.py
- tests/agent/test_pre_compress_checkpoint_contract.py
- tests/agent/test_profile_home_override_precedence.py
- tests/agent/test_project_skills.py
- tests/agent/test_prompt_cache_boundary.py
- tests/agent/test_prompt_suggestion.py
- tests/agent/test_protected_tail_pressure.py
- tests/agent/test_read_dedup_rewrite_boundaries.py
- tests/agent/test_redact_cards_memory.py
- tests/agent/test_refine_focus.py
- tests/agent/test_remote_fetch_ssrf_guard.py
- tests/agent/test_repair_reanchors_current_turn_user_idx.py
- tests/agent/test_review_fork_cache_scope.py
- tests/agent/test_review_idle_queue.py
- tests/agent/test_run_agent.py
- tests/agent/test_run_agent_conversation.py
- tests/agent/test_run_agent_tool_execution.py
- tests/agent/test_safe_worker_policy.py
- tests/agent/test_session_context_pin_system_split.py
- tests/agent/test_session_prompt_refresh.py
- tests/agent/test_shell_hooks_rewake.py
- tests/agent/test_side_question.py
- tests/agent/test_skill_app_snapshot.py
- tests/agent/test_skill_applied_notifications.py
- tests/agent/test_skill_bundles.py
- tests/agent/test_skill_cache_thrash.py
- tests/agent/test_skill_commands.py
- tests/agent/test_skill_commands_freshness.py
- tests/agent/test_skill_commands_reload.py
- tests/agent/test_skill_inline_shell_trust.py
- tests/agent/test_skill_invocation_description.py
- tests/agent/test_skill_scope_signature_memo.py
- tests/agent/test_skill_session_platform_gate.py
- tests/agent/test_skill_utils.py
- tests/agent/test_skills_auto_load.py
- tests/agent/test_skills_index_delta.py
- tests/agent/test_skills_index_dup_headers.py
- tests/agent/test_skills_index_dup_names_only.py
- tests/agent/test_skills_index_format.py
- tests/agent/test_skip_memory_store.py
- tests/agent/test_soul_legacy_bot_protocol.py
- tests/agent/test_soul_md_profile_isolation.py
- tests/agent/test_steer.py
- tests/agent/test_steer_compaction_persistence.py
- tests/agent/test_steer_replay_prefix.py
- tests/agent/test_steer_row_display_sidecar.py
- tests/agent/test_steer_stop_finalizer.py
- tests/agent/test_streaming_context_scrubber.py
- tests/agent/test_subagent_compact_skills.py
- tests/agent/test_subdirectory_hints.py
- tests/agent/test_system_prompt.py
- tests/agent/test_system_prompt_restore.py
- tests/agent/test_system_prompt_switch_invalidation.py
- tests/agent/test_title_generator.py
- tests/agent/test_title_input.py
- tests/agent/test_tool_batch_segmentation.py
- tests/agent/test_turn_base_display_anchor.py
- tests/agent/test_turn_context.py
- tests/agent/test_turn_path_session_reads.py
- tests/agent/test_voice_review_reasoning.py
- tests/approval/test_translate_execute_context.py
- tests/bots/test_bot_mode_probe.py
- tests/ci/test_catalog_core_imports.py
- tests/cli/test_cli_exit_abandoned_review_blackbox.py
- tests/cron/test_blueprint_catalog.py
- tests/cron/test_cron_kanban_env_isolation.py
- tests/cron/test_cron_prompt_injection_skill.py
- tests/cron/test_cron_run_time.py
- tests/cron/test_preflight_config.py
- tests/cron/test_scheduler.py
- tests/discord/test_restart_backfill_steered_message.py
- tests/e2e/core/upgrade/test_config_roundtrip_properties.py
- tests/e2e/core/upgrade/test_fresh_process_entrypoints.py
- tests/gateway/test_agent_cache.py
- tests/gateway/test_agent_cache_memory_lifecycle.py
- tests/gateway/test_api_server_memory_sessions.py
- tests/gateway/test_async_delegation_receipt_hygiene.py
- tests/gateway/test_bootstrap_deferred_integrity_scan.py
- tests/gateway/test_canonical_resume_display_projection.py
- tests/gateway/test_canonical_session_inventory.py
- tests/gateway/test_execute_claimed_cancel_stamp.py
- tests/gateway/test_hosted_room_discussion.py
- tests/gateway/test_housekeeping_profile_scope.py
- tests/gateway/test_hygiene_compaction_keeps_seeded_prompt.py
- tests/gateway/test_image_input_routing_runtime.py
- tests/gateway/test_line_plugin.py
- tests/gateway/test_local_closed_retirement.py
- tests/gateway/test_local_refine_keeps_session_resources.py
- tests/gateway/test_local_refine_review_guard.py
- tests/gateway/test_managed_worker_construct.py
- tests/gateway/test_memory_flush_on_reset.py
- tests/gateway/test_messaging_slash_command_fifo.py
- tests/gateway/test_personality_routed_profile.py
- tests/gateway/test_platform_entry_plugin_seams.py
- tests/gateway/test_plugin_idle_task_housekeeping.py
- tests/gateway/test_plugin_injected_turn.py
- tests/gateway/test_plugin_injected_turn_person_controls.py
- tests/gateway/test_refine_media_evidence.py
- tests/gateway/test_reset_cleanup_profile_scope.py
- tests/gateway/test_session_client_env.py
- tests/gateway/test_session_client_identity.py
- tests/gateway/test_session_hosted_rpc.py
- tests/gateway/test_session_llm_oneshot_pool.py
- tests/gateway/test_shutdown_abandoned_turn_blackbox.py
- tests/gateway/test_skill_slash_native_boundary.py
- tests/gateway/test_slack_forwarded_messages.py
- tests/gateway/test_slack_mention_humanization.py
- tests/gateway/test_stacked_skill_platform_disabled.py
- tests/gateway/test_startup_environment_probe.py
- tests/gateway/test_startup_first_turn_imports.py
- tests/gateway/test_telegram_contact_observe.py
- tests/gateway/test_telegram_group_gating.py
- tests/gateway/test_telegram_inline_picker.py
- tests/gateway/test_thread_tracker_merge_on_save.py
- tests/gateway/test_tui_context_breakdown_scope.py
- tests/gateway/test_unavailable_skill_hint.py
- tests/gateway/test_unavailable_skill_index.py
- tests/gateway/test_whatsapp_formatting.py
- tests/hermes_cli/backup/test_external_paths.py
- tests/hermes_cli/test_banner_skills.py
- tests/hermes_cli/test_cli_profile_toolsets.py
- tests/hermes_cli/test_cli_secret_capture.py
- tests/hermes_cli/test_cli_startup_maintenance_off_main_thread.py
- tests/hermes_cli/test_coalesce_session_args.py
- tests/hermes_cli/test_commands.py
- tests/hermes_cli/test_config_runtime_keys.py
- tests/hermes_cli/test_corelane_frozen_worker_skill_env.py
- tests/hermes_cli/test_dashboard_admin_endpoints.py
- tests/hermes_cli/test_discord_skill_clamp_warning.py
- tests/hermes_cli/test_discord_skill_scan_offloop.py
- tests/hermes_cli/test_env_export_prefix.py
- tests/hermes_cli/test_file_cache_same_tick_rewrite.py
- tests/hermes_cli/test_gateway_agent.py
- tests/hermes_cli/test_gh_shim.py
- tests/hermes_cli/test_history_commentary_display.py
- tests/hermes_cli/test_ignore_user_config_flags.py
- tests/hermes_cli/test_kanban_placement_failfast.py
- tests/hermes_cli/test_kanban_review_coverage_gate.py
- tests/hermes_cli/test_mac_clt_git_guard.py
- tests/hermes_cli/test_managed_write_guards.py
- tests/hermes_cli/test_memory_setup.py
- tests/hermes_cli/test_personality_single_owner.py
- tests/hermes_cli/test_plugin_cli_registration.py
- tests/hermes_cli/test_plugin_dependency_adoption.py
- tests/hermes_cli/test_plugin_docs_public_imports.py
- tests/hermes_cli/test_plugin_host.py
- tests/hermes_cli/test_plugin_host_locales.py
- tests/hermes_cli/test_plugin_host_return_types.py
- tests/hermes_cli/test_plugin_idle_tasks.py
- tests/hermes_cli/test_plugin_sdk.py
- tests/hermes_cli/test_plugin_session_client.py
- tests/hermes_cli/test_plugin_storage_contracts.py
- tests/hermes_cli/test_plugin_validate_private_imports.py
- tests/hermes_cli/test_plugins.py
- tests/hermes_cli/test_plugins_cmd_catalog.py
- tests/hermes_cli/test_plugins_live_notice.py
- tests/hermes_cli/test_portable_skill_name_clashes.py
- tests/hermes_cli/test_profile_distribution_swap.py
- tests/hermes_cli/test_profile_provision.py
- tests/hermes_cli/test_profiles.py
- tests/hermes_cli/test_profiles_memory_hooks.py
- tests/hermes_cli/test_profiles_run_elsewhere_runtime.py
- tests/hermes_cli/test_prompt_size.py
- tests/hermes_cli/test_prune_advisor.py
- tests/hermes_cli/test_repo_git_env_index_refresh.py
- tests/hermes_cli/test_sdk_extensions.py
- tests/hermes_cli/test_sdk_host_contracts.py
- tests/hermes_cli/test_serve_skill_maintenance.py
- tests/hermes_cli/test_session_skill_previews.py
- tests/hermes_cli/test_session_timeline.py
- tests/hermes_cli/test_sessions_repair_prompts.py
- tests/hermes_cli/test_sessions_rest_scaffold_notices.py
- tests/hermes_cli/test_shared_metrics_exit_flush.py
- tests/hermes_cli/test_shared_metrics_loop.py
- tests/hermes_cli/test_skill_catalog_slim.py
- tests/hermes_cli/test_skill_collision_visibility.py
- tests/hermes_cli/test_skills_config.py
- tests/hermes_cli/test_skills_hub.py
- tests/hermes_cli/test_skills_provider_filter.py
- tests/hermes_cli/test_update_modified_notice.py
- tests/hermes_cli/test_web_fs_rename.py
- tests/hermes_cli/test_web_server.py
- tests/hermes_cli/test_web_server_console_ws.py
- tests/hermes_cli/test_web_server_skills_profiles.py
- tests/hermes_cli/test_whatsapp_dashboard_repair.py
- tests/hermes_platform/test_declaration.py
- tests/persistence_sqlite/authority/test_terminal_retirement.py
- tests/persistence_sqlite/conversation_store/test_compaction_carry_timestamp.py
- tests/persistence_sqlite/conversation_store/test_steer_sidecar_display_identity.py
- tests/plugins/memory/test_config_schema.py
- tests/plugins/memory/test_disabled_provider_not_loaded.py
- tests/plugins/memory/test_discovery_sources.py
- tests/plugins/memory/test_gbrain_recall_nonfinite_score.py
- tests/plugins/memory/test_gbrain_recall_score_scales.py
- tests/plugins/memory/test_mem0_capture_drain_crash_route.py
- tests/plugins/memory/test_mem0_capture_foreign_home_seen.py
- tests/plugins/memory/test_mem0_capture_provenance.py
- tests/plugins/memory/test_mem0_capture_router_op_binary.py
- tests/plugins/memory/test_mem0_capture_router_retry.py
- tests/plugins/memory/test_mem0_client_outage.py
- tests/plugins/memory/test_mem0_conclude_queue.py
- tests/plugins/memory/test_mem0_destructive.py
- tests/plugins/memory/test_mem0_destructive_scope.py
- tests/plugins/memory/test_mem0_key_rotation.py
- tests/plugins/memory/test_mem0_prefetch_current_turn.py
- tests/plugins/memory/test_mem0_prefetch_floor.py
- tests/plugins/memory/test_mem0_rerank_guard.py
- tests/plugins/memory/test_mem0_selfhost.py
- tests/plugins/memory/test_mem0_temporal.py
- tests/plugins/memory/test_mem0_thread_lifecycle.py
- tests/plugins/memory/test_mem0_window.py
- tests/plugins/memory/test_refused_provider_tool_dispatch.py
- tests/plugins/test_category_listing_consent.py
- tests/plugins/test_memory_hook_registration.py
- tests/plugins/test_multiplex_plugin_cache_scope.py
- tests/plugins/test_plugin_loader.py
- tests/plugins/test_plugin_name_containment.py
- tests/pm/test_worker_publication.py
- tests/run_agent/test_run_agent_api_kwargs.py
- tests/run_agent/test_run_agent_init_memory.py
- tests/run_agent/test_steer_persist_cross_turn_prefix.py
- tests/run_agent/test_steer_queued_followup_cross_turn_prefix.py
- tests/run_agent/test_steer_timestamp_append_only.py
- tests/scripts/test_boundary_lint.py
- tests/scripts/test_check_agents_md_size.py
- tests/security/test_gitspawn_config_injection.py
- tests/skills/test_authoring_standards.py
- tests/skills/test_google_workspace_credential_files.py
- tests/skills/test_property_listings_skill.py
- tests/skills/test_skill_document_contracts.py
- tests/terminal_backends/test_credential_files.py
- tests/test_hermes_logging_package_names.py
- tests/test_p2_backfill_remainder.py
- tests/test_request_composition.py
- tests/test_scratch_dir.py
- tests/tools/test_apollo171_r5.py
- tests/tools/test_apollo171_r6.py
- tests/tools/test_apollo171_r7.py
- tests/tools/test_capability_fingerprint_skill_scope.py
- tests/tools/test_connectors_catalog.py
- tests/tools/test_connectors_tool.py
- tests/tools/test_cross_profile_guard.py
- tests/tools/test_delegation_profile_route.py
- tests/tools/test_docker_cache_visibility.py
- tests/tools/test_docker_network_config.py
- tests/tools/test_docker_staged_notes.py
- tests/tools/test_escape_drift_autocorrect.py
- tests/tools/test_gateway_skills.py
- tests/tools/test_hosted_deny_by_default.py
- tests/tools/test_hosted_host_effects.py
- tests/tools/test_hosted_tool_refusals.py
- tests/tools/test_hub_lock_non_utf8.py
- tests/tools/test_kanban_tools.py
- tests/tools/test_kanban_toolset_opt_in.py
- tests/tools/test_multiplex_tool_memo_scope.py
- tests/tools/test_plugin_skills.py
- tests/tools/test_review_171_prism.py
- tests/tools/test_setup_beat_plugin_skills.py
- tests/tools/test_skill_bundle_provenance.py
- tests/tools/test_skill_create_dir.py
- tests/tools/test_skill_env_passthrough.py
- tests/tools/test_skill_ledger.py
- tests/tools/test_skill_lock.py
- tests/tools/test_skill_pending_diff_batch.py
- tests/tools/test_skill_provenance_external.py
- tests/tools/test_skill_size_limits.py
- tests/tools/test_skills_hub.py
- tests/tools/test_skills_hub_generic_dir.py
- tests/tools/test_skills_hub_github_fetch.py
- tests/tools/test_skills_hub_install_isolation.py
- tests/tools/test_skills_hub_redirect_guard.py
- tests/tools/test_skills_parse_memo.py
- tests/tools/test_skills_scan_metadata.py
- tests/tools/test_skills_signature_settling.py
- tests/tools/test_skills_sync.py
- tests/tools/test_skills_upstream_provenance.py
- tests/tools/test_windows_agent_loop_papercuts.py
- tests/tui_gateway/test_change_watcher.py
- tests/tui_gateway/test_change_watcher_idle_cpu.py
- tests/tui_gateway/test_command_catalog_cache.py
- tests/tui_gateway/test_container_backend_workdir.py
- tests/tui_gateway/test_gui_surface_toolsets.py
- tests/tui_gateway/test_hud_surface_note.py
- tests/tui_gateway/test_human_input_hooks_tui.py
- tests/tui_gateway/test_multi_profile_hosting_fail_closed.py
- tests/tui_gateway/test_personality_clobbers_system_prompt.py
- tests/tui_gateway/test_protocol.py
- tests/tui_gateway/test_run_thread_publish_vs_interrupt.py
- tests/tui_gateway/test_secret_capture_session.py
- tests/tui_gateway/test_session_agent_cwd.py
- tests/tui_gateway/test_session_work_publish_order.py
- tests/tui_gateway/test_sudo_command_context.py
- tests/tui_gateway/test_tui_gateway_server.py
- tests/tui_gateway/test_tui_gateway_server_config_and_slash.py
- tests/tui_gateway/test_tui_gateway_server_dispatch_and_redirect.py
- tests/tui_gateway/test_tui_gateway_server_prompt_submit.py
- tests/tui_gateway/test_undo_command.py
- tests/tui_gateway/test_vault_prompt_unanswered.py
