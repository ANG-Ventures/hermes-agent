# Lane 31 (compression), card t_0edd2326

ours 3307790714c3, theirs 8868ca718caa, fingerprint cfc9b604f4d8 matched (twice, on two hosts). 21 files resolved, 1 deleted, 13 extra edits. The commit is not buildable alone.

## Files: product
- agent/conversation_compression.py: upstream's structure (storage handle, `child = dict(...)`, engine wrappers). Fork behaviour put back: in-chat announce and stats, Blackbox compaction row, `trigger_reason`, compactions-in-flight count, tool-notice split and reinsert, summary cancel signal, `static_prefix_kwargs` with `prompt_for_persistence` on both store paths (lane 44's note). The `TypeError` fallback for old engines is now `_with_legacy_call_shape`, applied to the engine's own `compress` before `wrap_compress_with_native_manual`, because that wrapper hides the signature. Residual risk: the tool-notice split runs per call inside the turn-identity retry; read `_without_tool_notice_events` first in review.
- agent/context_compressor.py: upstream's structure (typed turns, data_use, prune mixin). Fork: safeguard-refusal latch, refusal fallback routes, priced summary call, skew calibration, effectiveness record. The latch keeps the sampled turn TEXT as its key, taken before `TYPED_TURNS_POINTER` replaces it: the pointer is a constant and would match every conversation. Residual risk: the redaction is now signing material plus derived text.
- agent/context_compressor_summary.py: both sides. The auto-focus flag is set and cleared around upstream's call.
- agent/compression_facade.py: both sides. Fork: abort flag with reason and waited time, `trigger_reason`, reset of `_context_rejected_tokens` after a rewrite.
- agent/context_engine/contract.py: git followed the move from agent/context_engine.py; the fork's skew calibration, below-threshold announce and per-class ratios are on upstream's contract. `should_defer_preflight_to_real_usage` stays out of the base class, as on the fork; callers use getattr.
- agent/context_engine.py: deleted, upstream made it a package.
- agent/conversation_compression_deadline.py: the fork's `reconcile_timeouts` replaces upstream's idle clamp to the auxiliary budget (#114594), which it covers. An operator-set value is honoured as written; only a default is raised.
- agent/conversation_compression_manual.py: both sides. `trigger_reason` is `manual_compress_command`, or the automatic owner's own name. A no-op hands back the caller's own list.
- agent/conversation_compression_reply_anchor.py: upstream's rewrite. The fork's `_kept_head_len` now feeds upstream's `min_pos` floor.
- agent/manual_compression_feedback.py: both sides. The abort warnings keep the fork's emoji form.
- agent/message_metadata.py: upstream moved the uid helpers to session_rules/turns.py; taken. Route-note prefix, pending rewrite, `OVERSIZED_USER_PROMPT` and `UNANSWERED_VOICE_NOTE_KEY` are re-exported from lane 23's session_rules/fork_markers.py, so each has one definition.
- agent/message_sanitization.py: the fork's close contract wins: every closing row has `finish_reason: interrupt_close`, also when the turn was stopped. Upstream's stopped mark is carried by `display_metadata.interrupted`, which session_rules/turns.py and safe_continuation.py read too. Residual risk: a reader that looks only at finish_reason `interrupted` (the lane 44 FOLLOWUP).
- agent/moa_loop.py: both sides. A late advisor call also deposits its pricing row. `_fold_pending_accounting` differs from upstream on purpose: usage that was not measured is kept as unknown, not dropped.
- agent/title_generator.py: upstream plus the fork's `derived_only_platforms`.
- plugins/context_engine/__init__.py: upstream's loader plus the fork's load lock, slow-load log line and host token counter.

## Files: tests
- tests/agent/test_context_compressor.py: upstream's file plus the fork's calibration classes. Cases the fork never changed and upstream removed are gone.
- tests/agent/test_compression_concurrent_fork.py: upstream's file plus the fork cases, moved from SessionDB to the storage handle. Dropped: `test_missing_lock_subsystem_fails_open_not_infinite_loop` and its class double (upstream removed `_lock_api_is_absent_on_session_db`, the fork had not changed it, so an absent lock API now skips compression), and `test_nominal_sessiondb_impostor_fails_closed` (same check as the AttributeError case of `test_nonmissing_lock_lookup_errors_fail_closed`). The test-only attribute `_compression_lock_ttl_seconds` is gone with upstream's fixed 300 s; the tests shorten the first claim on the handle instead. The review-fork case is the fork's: a review never compacts.
- tests/agent/test_title_generator.py: upstream's file plus `TestDerivedOnlyPlatforms`, moved to the storage handle.
- tests/agent/test_message_sequence_repair.py, test_compression_last_assistant_anchor.py, test_compression_rotation_state.py, test_replay_cleanup.py: upstream's file plus the fork's own cases.

## Extra edits
- agent/context_engine/__init__.py: re-exports four fork helpers that turn_api_call, turn_context_compaction and turn_preflight import. Upstream's agent/context_engine/host.py is unchanged and not in this commit; take it from the merge.
- agent/route_identity.py: `message_uid_or_none` comes from session_rules.turns.
- tests/agent/test_below_threshold_compaction_announce.py, test_below_threshold_announce_config.py, test_compaction_preemption_gate.py, test_per_class_skew_calibration.py, test_skew_model_keyed_calibration.py, test_skew_seed_scale_up.py, test_skew_telemetry.py: names repointed to agent.context_engine.contract. test_skew_model_keyed_calibration also writes its corrupt row through sqlite3, because the old store's `_conn` is gone.
- tests/agent/test_close_interrupted_tool_sequence.py: upstream's two new finish_reason asserts state the fork's `interrupt_close`.
- tests/agent/test_compression_fence_cancels_aux_stream.py: moved from SessionDB to the storage handle.
- tests/agent/test_interrupt_placeholder_not_replayed.py: `build_api_messages` no longer takes `moa_config` (lane 28's final branch).
- tests/agent/test_interrupt_close_owns_transcript.py: the source-text assert accepts lane 28's `getattr(agent, "provider", None)` form.

No other pushed slice 3 branch changes any of the resolved files or extra edits (branches as fetched at about 03:20 PST).

## Registry features
The lane lists none in LANES-20261222-s3.json (`registry_features: []`).

## Follow-ups
- FOLLOWUP: agent/session_persistence.py (lane 33): keep the fork's write_user_row_content, _persisted_content_projection, _persist_lock and _PENDING_USER_REWRITE_MAX_FLUSHES; agent/route_identity.py imports them. The first two are present in lane-33-wip.
- FOLLOWUP: agent/turn_overflow.py (lane 35), line 306 on lane-35-wip: import split_user_originated_turn from session_rules.turns, not agent.context_compressor (it is not there any more).
- FOLLOWUP: persistence/sqlite/conversation/_store/sessions.py (lane 44), classify_session_status, line 302: `if normalized_finish_reason in ("interrupted", "interrupt_close"):`; the close row this lane writes has finish_reason interrupt_close.
- FOLLOWUP: session_rules/fork_markers.py (lane 23) must be applied together with this lane: agent/message_metadata.py now re-exports OVERSIZED_USER_PROMPT and UNANSWERED_VOICE_NOTE_KEY from it (lane 23's own FOLLOWUP 3, done here).
- FOLLOWUP: agent/turn_context.py (lane 28) must keep carry_turn_sidecar_into_compacted; agent/conversation_compression.py imports it. Present on parity/s3/lane-28.
- FOLLOWUP: agent/conversation_loop.py (lane 38) must keep _current_turn_tail_tool_index, _settle_unaccepted_billed_responses and _build_moa_pricing_calls. All three are present in lane-38-wip.
- FOLLOWUP: gateway/session.py (lane 34), line 3066 on lane-34-wip: gateway/session_persistence.py line 760 calls self._seed_chat_model_pins(entries), but the class only has _seed_chat_model_pins_locked(self). Give both one name and one signature; else every cold load of the session index raises AttributeError (test_replay_cleanup.py::test_gateway_branch_never_persists_projected_orphan).

## Fork behaviours and their guards
"Mutation" means the behaviour was taken out and the named test went red. The others are named tests that pass now; removal was not tried.
- Old-engine `TypeError` fallback: test_compression_concurrent_fork.py::test_typeerror_fallback_exception_stops_lock_refresher. Mutation.
- `derived_only_platforms`: test_title_generator.py::TestDerivedOnlyPlatforms. Mutation, 4 red.
- Announce, stats, Blackbox compaction row: test_compaction_announce.py, test_compaction_stats_degrade_observability.py, test_inturn_stats_render_gate.py, test_blackbox_compaction_cost_lcm.py.
- `trigger_reason`: test_compaction_trigger_coverage.py, test_manual_compress_trigger_attribution.py.
- Summary cancel signal: test_compression_fence_cancels_aux_stream.py.
- Compactions-in-flight count: tests/gateway/test_restart_drain_waits_for_compaction.py.
- Refusal latch, refusal routes, signing redaction: test_compression_safeguard_refusal_latch.py, test_aux_fallback_chain_auto_rung.py, test_compaction_signing_material_redaction.py.
- Skew calibration and announce: the seven skew, preemption and below-threshold files.
- Timeout reconciliation and abort honesty: test_compress_context_progress_timeout.py, tests/gateway/test_compress_abort_honesty.py.
- Interrupt close contract: test_close_interrupted_tool_sequence.py, test_interrupt_close_owns_transcript.py, test_interrupt_placeholder_not_replayed.py.
- Priced summary call: tests/plugins/blackbox/test_cache_monitoring.py.
- Loader lock: tests/context_engine/test_loader_import_race.py.

- NO-GUARD: `_kept_head_len` in conversation_compression_reply_anchor.py. With `kept_head=0`, test_compression_last_assistant_anchor.py still passes 20 of 20.
- NO-GUARD (in this tree): tool-notice split and reinsert. test_confab_notice_compaction_stats.py covers it but cannot run yet, see the table.
- NO-GUARD (in this tree): reset of `_context_rejected_tokens`. tests/run_agent/test_same_pool_fallback.py names it, but tests/run_agent does not collect: tests/agent/conftest.py lacks `_block_real_claude_keychain` in the scaffold.
- NO-GUARD: `static_prefix_kwargs` on the two compression store paths. test_runtime_session_store_fork_fields.py covers the store side only.

## OPERATOR-DECISION
- OPERATOR-DECISION: the closing row of a stopped turn keeps the fork's `finish_reason: interrupt_close`; upstream writes `interrupted`. The fork's behaviour is kept, and upstream's readers get `display_metadata.interrupted`.

## Tests
Single files through the test gate on msa2-1, sandboxed HOME, HERMES_HOME unset. The tree is a scaffold: this lane's files, the sibling branches as fetched earlier this morning, upstream's side for the rest. It is not the assembled tree.

| File | Passed | Failed | Class of each red |
|---|---|---|---|
| tests/agent/test_context_compressor.py | 225 | 0 | |
| tests/agent/test_title_generator.py | 135 | 0 | |
| tests/agent/test_compression_concurrent_fork.py | 61 | 1 | test_review_fork_never_compacts_oversized_snapshot: BLOCKED-BY lane 38 (`_current_turn_tail_tool_index`) and lane 33 (`write_user_row_content`) |
| tests/agent/test_message_sequence_repair.py | 70 | 0 | |
| tests/agent/test_compression_last_assistant_anchor.py | 20 | 0 | |
| tests/agent/test_compression_rotation_state.py | 36 | 0 | |
| tests/agent/test_replay_cleanup.py | 45 | 1 | BLOCKED-BY lane 34 (`_seed_chat_model_pins`) |
| tests/agent/test_close_interrupted_tool_sequence.py | 4 | 0 | |
| tests/agent/test_below_threshold_compaction_announce.py | 11 | 0 | |
| tests/agent/test_below_threshold_announce_config.py | 5 | 0 | |
| tests/agent/test_compaction_preemption_gate.py | 17 | 0 | |
| tests/agent/test_per_class_skew_calibration.py | 36 | 0 | |
| tests/agent/test_skew_model_keyed_calibration.py | 25 | 0 | |
| tests/agent/test_skew_seed_scale_up.py | 15 | 0 | |
| tests/agent/test_skew_telemetry.py | 15 | 0 | |
| tests/agent/test_compression_fence_cancels_aux_stream.py | 5 | 0 | |
| tests/agent/test_interrupt_placeholder_not_replayed.py | 16 | 0 | |
| tests/agent/test_interrupt_close_owns_transcript.py | 6 | 0 | |
| tests/agent/test_compaction_trigger_coverage.py | 4 | 0 | |
| tests/agent/test_manual_compress_trigger_attribution.py | 4 | 0 | |
| tests/agent/test_compaction_announce.py | 97 | 0 | |
| tests/agent/test_compaction_stats_degrade_observability.py | 8 | 0 | |
| tests/agent/test_inturn_stats_render_gate.py | 16 | 0 | |
| tests/agent/test_blackbox_compaction_cost_lcm.py | 7 | 0 | |
| tests/agent/test_compression_safeguard_refusal_latch.py | 15 | 0 | |
| tests/agent/test_aux_fallback_chain_auto_rung.py | 13 | 0 | |
| tests/agent/test_compaction_signing_material_redaction.py | 22 | 0 | |
| tests/agent/test_compress_context_progress_timeout.py | 19 | 0 | |
| tests/agent/test_pre_compress_memory_context_handoff.py | 5 | 0 | run only with the TypeError fallback removed |
| tests/gateway/test_compress_abort_honesty.py | 39 | 0 | |
| tests/gateway/test_restart_drain_waits_for_compaction.py | 9 | 0 | |
| tests/context_engine/test_loader_import_race.py | 2 | 0 | |
| tests/plugins/blackbox/test_cache_monitoring.py | 22 | 0 | |
| tests/agent/test_runtime_session_store_fork_fields.py | 8 | 0 | |
| tests/agent/test_usage_unknown_consumers.py | 27 | 5 | BLOCKED-BY lane 38 (`_build_moa_pricing_calls`) |
| tests/agent/test_moa_usage_and_context.py | 21 | 6 | 4 BLOCKED-BY lane 38 (`_settle_unaccepted_billed_responses`); the 2 concurrent-reset cases wait on a thread that died, probably of the same error, not traced |
| tests/agent/test_confab_notice_compaction_stats.py | 0 | 1 | BLOCKED-BY lane 38 (`_current_turn_tail_tool_index`) |
| tests/agent/test_stream_surrogate_splicer.py | 10 | 3 | 1 is run_agent.py on upstream's side (lane 33 keeps the fork's classifier); 2 are the Anthropic streaming path outside this lane (likely lane 14), cause not traced |
| tests/agent/test_route_note_ingest.py | 25 | 42 | At least 27 BLOCKED-BY: `write_user_row_content` and `_PENDING_USER_REWRITE_MAX_FLUSHES` (lane 33), `_current_turn_tail_tool_index` (lane 38), `moa_config` passed to `build_api_messages` and old SessionDB methods (stale test, no lane). The rest were not classed one by one |

Not run: everything under tests/run_agent (conftest, above) and every other test file that names these modules. The base commit was not run for comparison.

## Checks
- Conflict markers, all four tokens, 34 files: 0 lines.
- `py_compile`, 34 files: ok. No data files in this lane.
- `ruff --select F811,F821` (redefinition, undefined name): All checks passed!
- Name comparison against both sides, every non-empty line:
      fork-only missing ['_NominalSessionDBImpostor', '_NominalSessionDBImpostor.__getattr__', '_NominalSessionDBImpostor.__init__', '_NominalSessionDBImpostor.create_session', '_make_legacy_session_db_class', 'test_missing_lock_subsystem_fails_open_not_infinite_loop', 'test_nominal_sessiondb_impostor_fails_closed']
      up-only missing ['ContextEngine.should_defer_preflight_to_real_usage']
      fork-only missing ['OVERSIZED_USER_PROMPT', 'UNANSWERED_VOICE_NOTE_KEY']
      agent/message_metadata.py dup ['without_persistence_fields']
  Explained: the seven test_compression_concurrent_fork names are the dropped cases under "Files: tests"; `should_defer_preflight_to_real_usage` under contract.py; the two message_metadata names are re-exports now; `without_persistence_fields` is a pair of `@overload` stubs plus the function.
