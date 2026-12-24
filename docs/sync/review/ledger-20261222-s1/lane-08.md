# Lane 08 (agent loop) ledger, parity slice 1

Card t_8d32b34e. Conflict set reproduced with git 2.53.0; fingerprint 04ea59d0d611627a7ed71570d51f58837ef8efb4e7327e1d0cfd4b2b8a61e182 matched. 24 files: 23 resolved, 1 kept deleted. 4 extra edits.

OPERATOR-DECISION: turn lease while state.db is locked. The two sides disagree and I kept the fork's rule. Upstream interrupts the turn before the lease row's committed expiry, always. The fork (nine kanban workers were killed on 2026-11-10, t_61a89317) keeps the turn past expiry for as long as a lock-free read still names this holder. Cost of the fork rule: if a successor claims the expired row, both can run until the next re-check, at most one 5 s step plus one 20 s write wait (22 s in the probe). Transcript writes are fenced on the holder in that window. Two upstream tests pin the other rule (first FOLLOWUP). To switch to upstream's rule, make `refresh_tick` stop when `_validity_left()` runs out, whatever the holder read says.

## Files

| File | Choice | Why | Residual risk |
|---|---|---|---|
| agent/agent_init.py | upstream + fork | Fallback chain setup moved out (see extra edits). `_tool_catalog_fn` kept and used with upstream's session toolset drops. Memory init uses the fork's `initialize_for_agent` and upstream's `say=` warning. | none found |
| agent/agent_runtime_helpers.py | upstream + fork | `restore_primary_runtime` calls upstream's `reinstall_primary_runtime`; fork parts run after it: explicit None reasoning, model slot, announce dedupe reset, auxiliary route sync. The Codex early-reopen check now runs before the fork's single restore predicate, so the predicate reads the lifted cooldown. Dead-connection helpers left for upstream's new module (the fork had not changed them). | The restore predicate now runs after the entitlement check, so an unentitled primary returns without a "restore refused" ledger row. |
| agent/coding_context.py | upstream + fork | Upstream's hardened git env, with the fork's `--no-optional-locks`. | none |
| agent/compression_facade.py | both | `trigger_reason` and `snapshot_is_current` both forwarded. | none |
| agent/context_compressor.py | upstream + fork | Upstream's `_apply_summary_route`. The fork's refusal fallback goes through it as the pinned route, so it replaces the whole route instead of merging over it. | none found |
| agent/conversation_compression.py | upstream + fork | Row ids and timestamps both loaded on snapshot adoption (`_load_durable_conversation` takes extra kwargs). Child row gets the session yolo flag, the primary-identity prompt and the static prefix. Both sides had added the same host-cancel verdict; upstream's variable, fork's log line. | none found |
| agent/conversation_loop.py | upstream + fork | Upstream's `_codex_app_server_turn`, prelude and voice route. The fork's try/finally kept; `end_voice_turn_route` runs last in it, so a failure there cannot skip closing the steer. | none found |
| agent/message_metadata.py | both | Union of the persistence-only fields. | none |
| agent/message_sanitization.py | fork + upstream | Fork's close function (flags, dangling tool_calls, assistant tail) with upstream's hidden row builder and new wording. | none found |
| agent/prompt_builder.py | upstream + fork | Upstream's tiered catalog, plugin rows and duplicate note. Fork's compact index, promoted skills and parse cache kept; promoted skills and plugin rows are both in the cache key. | A promoted skill is matched by its listed name, so a duplicate listed by path is not promoted by its bare name. |
| agent/shell_hooks.py | fork | The fork already blocks every non-zero exit of a fail-closed hook, and names the crash. Upstream's new check would never be reached. | none |
| agent/tool_executor.py | both | One spill file per part (upstream), card mask before the write (fork). | none |
| agent/turn_context.py | both | Fork's split of the memory prefetch kept, with upstream's additions. | none found |
| agent/turn_facade_lease.py | fork rule on upstream's deadline | See OPERATOR-DECISION. Validity is the earlier of upstream's committed expiry and the fork's monotonic TTL. Write patience is capped so a wait ends before expiry. The lock test uses upstream's `is_sqlite_lock_error`. | Two upstream tests, first FOLLOWUP |
| agent/turn_iteration_prep.py | both | Upstream's `_neutralise_replay_echo_ghosts` replaces the inline ghost filter; upstream's restart_count reset kept. | none found |
| agent/turn_recovery.py | upstream + fork | Upstream's shared Retry-After reader, caps and status flow. Fork's exhausted-seat policy and pool-capacity wait put back. | Needs `provider_retry_after_seconds`, `RETRY_AFTER_CAP_S`, `LIVE_RETRY_WAIT_CAP_S` and `resolve_retry_after` from agent/retry_utils.py, which another lane resolves. |
| agent/turn_tool_round.py | upstream import | Only `normalize_provider_tool_call_ids` is used. | none |
| agent/turn_usage.py | both | Fork's snapshot and unknown flags, upstream's `task=`. | `update_token_counts` in hermes_state_usage.py must accept both; another lane resolves it. |
| tests/agent/test_run_agent.py | kept deleted | The fork split it. Its two upstream changes are ported (extra edits). | Three tests still import it, FOLLOWUP |
| tests/agent/test_empty_response_recovery_persistence.py | union | Fork's hidden-close asserts, using the placeholder constant. | none |
| tests/agent/test_primary_runtime_restore.py | union | Tests from both sides. | none |
| tests/agent/test_shell_hooks.py | union | Two upstream tests asserted upstream's message text; they now assert the fork's text and still require a block. | none |
| tests/agent/test_turn_finalizer_interrupt_alternation.py | upstream | Upstream's assert replaces the fork's looser one. | none |
| tests/agent/test_verification_evidence.py | union | No test from either side is missing. | none |

## Extra edits

- agent/agent_init_fallback.py: the fork's `_pending_stream_error_reason` reset and `_last_fallback_announced` carried into upstream's moved `_init_fallback_chain`.
- agent/conversation_compression_telemetry.py: the fork's `remediation` and `attempt_metadata` carried into the moved emitter. Caller-supplied metadata never defers to the compressor's failure class.
- tests/run_agent/test_run_agent_tool_exec.py: the cancelled-hook test now covers sequential and concurrent, as upstream's does.
- tests/run_agent/test_run_agent_conversation.py: the `answer_in_reasoning` line.

## Registry features

Read by grep in the resolved files. Their canary tests were not run.

- row 26 (transitions announce once): agent/agent_runtime_helpers.py `restore_primary_runtime`, recovery emit block and dedupe reset (about lines 1714 to 1800); init field in agent/agent_init_fallback.py line 39.
- row 27 (effort-only changes): same block; `_old_reasoning_config` is captured before the reinstall and the explicit None is restored after it. `recovery_should_announce` line 1509.
- row 28 (subscription caps are a quota): agent/agent_runtime_helpers.py lines 4154 to 4167 and 4325 to 4341, agent/conversation_loop.py from line 581.
- row 32 (wall budget): agent/turn_context.py line 745, per-turn reset kept.
- row 33 (deploy-drain credit): agent/turn_recovery.py lines 2204 to 2253.
- row 45 (platform_message_id): agent/turn_context.py lines 676 and 911.
- row 54 (deferred engine shutdown): the registry paths are agent/turn_facade.py and siblings, not a conflict file here. Nothing for it in agent/turn_facade_lease.py.
- row 66 (summed reading after a usage-less reply): agent/turn_usage.py lines 126 and 190 to 238.
- row 75 (tool argument key order): agent/agent_init.py line 783, agent/conversation_loop.py lines 1076 to 1141.

## Names not carried over

Per file, function names one side has and the result lacks:

- agent/context_compressor.py: `_skill_result_failure_suffix`, `ContextCompressor._feasibility_skip` (the fork had not changed the second since the merge base).
- agent/turn_iteration_prep.py: `_is_scaffold_ghost`, replaced by `_neutralise_replay_echo_ghosts`.
- agent/agent_init.py: `_fallback_entries`, `_init_fallback_chain`, moved to agent/agent_init_fallback.py.
- agent/conversation_compression.py: `_emit_compression_attempt_telemetry`, `_emit_aborted_attempt_telemetry`, `_codex_compaction_cooldown_remaining`, moved by upstream.
- agent/prompt_builder.py: `_collect_extra_skills`, replaced by the tiered catalog.
- agent/agent_runtime_helpers.py: `_socket_is_dead`, `cleanup_dead_connections`, moved by upstream.
- From upstream's side: `_memory_turn_start_and_prefetch` (the fork split it; upstream did not change it), `_spawn.failed`, `test_empty_stdout_passes_fail_closed`, `test_fail_closed_missing_command_blocks`.

## Checks

- Conflict markers and `python -m py_compile` on the 23 resolved files and 4 extra edits: clean.
- Function and test names against both sides: only the names above are missing; no new duplicates.
- Lines each side added and the result lacks: listed by script and read.
- `from agent.X import name` and quoted `agent.X.name` patches across the tree, for this lane's modules: no import names something missing. The two `get_all_skills_dirs` patches are in FOLLOWUP.
- ruff F, E9, PLE on the resolved files: no undefined name except `_INTERRUPT_CLOSE_CONTENT` in `__all__`, already on the fork tip. Unused imports are reported and left.
- Test files: NOT RUN, none of them. They need modules other lanes still have in conflict.
- Probe script instead, against the real lane modules, with 17 conflicted sibling modules and psutil stubbed, and retry_utils, route_binding and fallback_wiring functions faked. It shows this lane's logic, not the merged system. Output:

```
lock once -> renewed, no interrupt
locked past TTL, row ours -> kept, renewed at 628.0 waits [5.0, 10.0, 20.0, 30.0, 30.0, 5.0, 5.0, 5.0, 5.0, 5.0, 5.0, 5.0, 5.0, 5.0, 5.0, 5.0, 5.0, 5.0, 5.0, 5.0] patience [20.0, 20.0, 20.0, 20.0, 20.0, 20.0, 18.0, 20.0, 20.0, 20.0, 20.0, 20.0, 20.0, 20.0, 20.0, 20.0, 20.0, 20.0, 20.0, 20.0, 20.0]
successor -> stopped at [(323.0, 'Session turn lease lost; stopping to protect the transcript.')]
non-lock error -> stopped at [(275.0, 'Session turn lease could not be refreshed; stopping to protect the transcript.')]
owner unreadable -> stopped at [(275.0, 'Session turn lease could not be refreshed; stopping to protect the transcript.')]
rowcount 0 -> stopped at once
lease probes ok
close_interrupted ok
telemetry ok
import ok agent.turn_tool_round
import ok agent.message_metadata
import ok agent.coding_context
import ok agent.turn_usage
import ok agent.context_compressor
import ok agent.turn_iteration_prep
import ok agent.compression_facade
import ok agent.tool_executor
import ok agent.turn_context
import ok agent.shell_hooks
import ok agent.agent_init
import ok agent.message_sanitization
import ok agent.conversation_loop
import ok agent.turn_recovery
import ok agent.turn_facade_lease
import ok agent.conversation_compression
import ok agent.prompt_builder
import ok agent.agent_runtime_helpers
shell hooks ok
multimodal spill ok
skills index render ok
build_skills_system_prompt ok (tiers, plugin rows, compact + promoted)
refusal override route ok; stubbed: 17
compute_error_backoff ok
restore_primary_runtime ok
```

## FOLLOWUP

FOLLOWUP: tests/agent/test_turn_facade_lease.py (no lane, merged without a conflict) needs two upstream cases rewritten or it stalls CI. test_refresh_tick_sqlite_lock_keeps_the_turn: the merged refresh_tick retries inside the tick, so with the real clock it waits about 270 s and then fails; stub lease._backoff_wait and give the db a holder read. test_lock_tolerance_never_outlives_the_committed_row_expiry: its second half holds the write lock around refresh_tick() and expects an interrupt, but the row still names this holder, so the tick never returns. Keep the first half; in the second make the holder read fail (interrupt before expiry) or name a successor (interrupt). See the OPERATOR-DECISION in the ledger.

FOLLOWUP: tests/agent/test_run_agent_interrupt_hook.py (no lane, new from upstream): delete it. It imports tests.agent.test_run_agent, which stays deleted, so it fails at collection. Its sequential and concurrent cases are ported into tests/run_agent/test_run_agent_tool_exec.py.

FOLLOWUP: tests/agent/test_turn_user_intervened.py line 11 and tests/agent/test_reasoning_only_stop_persistence.py line 215 (no lane): import _mock_response from tests.run_agent._run_agent_helpers instead of tests.agent.test_run_agent.

FOLLOWUP: Placeholder wording: upstream changed _INTERRUPTED_PLACEHOLDER from '[response interrupted]' to '[interrupt: no assistant output for this turn]'. Fork tests that pin the old literal should import the constant: tests/agent/test_interrupt_close_flag.py (32, 97), tests/agent/test_interrupt_placeholder_not_replayed.py (64, 91, 102, 194), tests/e2e/test_interrupt_close_owns_transcript_e2e.py (52), tests/gateway/test_resume_flag_roundtrip.py (52), tests/run_agent/test_resume_notice_append_only.py (96). tests/agent/test_replay_echo_retirement.py uses the old literal on purpose.

FOLLOWUP: tests/agent/test_subagent_compact_skills.py line 53 and tests/tools/test_skill_manage_library_fallback.py line 152: they patch agent.prompt_builder.get_all_skills_dirs, which prompt_builder no longer imports (AttributeError). Patch agent.prompt_builder.get_skill_search_roots to return (tier, dir) pairs.

FOLLOWUP: agent/voice_turn_route.py / agent/route_binding.py (no lane): reinstall_runtime_snapshot keeps the current reasoning_config when the snapshot holds an explicit None. restore_primary_runtime corrects that for the primary restore; the end of a voice turn does not, so a session with no reasoning config can keep the voice route's. Move the correction into reinstall_runtime_snapshot (test `"reasoning_config" in rt`).

FOLLOWUP: docs/sync/fork-features.json (no lane): add agent/agent_init_fallback.py and agent/route_binding.py to the paths of rows 26 and 27; the announce dedupe field and the primary restore now run through them.

FOLLOWUP: agent/message_sanitization.py: __all__ names _INTERRUPT_CLOSE_CONTENT, which is defined nowhere. Already so on the fork tip; left alone. `from agent.message_sanitization import *` would fail.
