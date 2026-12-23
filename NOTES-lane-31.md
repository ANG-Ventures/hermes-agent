# Lane 31 (compression) WIP notes, card t_0edd2326, parked by the operator

WIP branch only. This file and lane-31-wip-tools/ do NOT go into parity/s3/lane-31.

## Done
- Fingerprint cfc9b604... matched. All 21 lane files have no conflict markers and compile (lane-31-wip-tools/files.txt).
- Name comparison against both sides: nothing fork-only or upstream-only is missing, except ContextEngine.should_defer_preflight_to_real_usage in contract.py (fork removed it from the base class on purpose; callers use getattr).
- deleted: agent/context_engine.py (upstream made it a package).
- extra_edits so far (extra.txt): agent/context_engine/__init__.py re-exports 4 fork helpers used by turn_api_call, turn_context_compaction, turn_preflight; agent/route_identity.py imports message_uid_or_none from session_rules.turns; 7 fork tests repointed to agent.context_engine.contract.

## Choices to put in the ledger
- context_compressor: upstream structure (typed turns, data_use, prune mixin). Refusal latch keeps the sampled turn TEXT as its key, taken before TYPED_TURNS_POINTER replaces it (the pointer is a constant and would match every conversation). Redaction = signing + derived text.
- conversation_compression: TypeError fallback moved to _with_legacy_call_shape, applied to the engine's own compress BEFORE wrap_compress_with_native_manual (the wrapper hides the signature). Tool-notice split/reinsert is _without_tool_notice_events, per call inside compress_keeping_turn. static_prefix_kwargs + prompt_for_persistence on both store paths (lane 44 note). cost_sink, trigger_reason kept.
- reply_anchor: fork _kept_head_len feeds upstream's min_pos floor.
- moa_loop: late advisor call also deposits its pricing row; unknown (unmeasured) usage is not dropped by _fold_pending_accounting.
- message_sanitization: closing row keeps finish_reason interrupt_close even when stopped; the stopped mark is display_metadata.interrupted.
- manual: trigger_reason manual_compress_command, or the automatic trigger's own name. Abort warnings use the fork's emoji form.
- test_context_compressor: TestUpdateFromResponse and other cases the fork never changed dropped as upstream did; the fork calibration classes kept.

## FOLLOWUP lines to write
- persistence/sqlite/conversation/_store/sessions.py classify_session_status (lane 44): treat finish_reason interrupt_close as interrupted, like "interrupted".
- agent/turn_overflow.py (lane 35 wip): split_user_originated_turn is not in agent.context_compressor; import from session_rules.turns. Re-check, seen in a wip branch.
- agent/turn_context.py (lane 28) must keep carry_turn_sidecar_into_compacted; conversation_compression imports it.
- session store (lane 23) needs OVERSIZED_USER_PROMPT and UNANSWERED_VOICE_NOTE_KEY; both still live in agent/message_metadata.py.

## Left
1. tests/agent/test_compression_concurrent_fork.py: old SessionDB is used but not imported (helper classes at the top, test_failed_in_place_commit_rolls_back_live_transcript, and the fork-only block at the end). Port to storage_handle/seed_session, or drop with a reason where the lock-API doubles have no subject left.
2. tests/agent/test_title_generator.py TestDerivedOnlyPlatforms: same SessionDB port.
3. tests/agent/test_close_interrupted_tool_sequence.py (new extra edit): expects finish_reason "interrupted" and no finish_reason on a truncated close; change to the fork contract above.
4. Run the test files, class reds, write docs/sync/review/ledger-20261222-s3/lane-31.md and .json, push ONE commit on 3307790714c3 as parity/s3/lane-31.

## Tests run (scaffold tree with sibling wip branches and stand-ins)
- test_context_compressor.py: 223 passed, 2 failed. Both reds: import of writer_autocheckpoint_enabled missing in sqlite_support (store lanes). Not re-run after the stand-in.
- test_compression_last_assistant_anchor.py: 20 failed, all seen reds were a missing module in another lane's file; not re-run since.
- test_message_sequence_repair.py: did not collect, same cause; not re-run.
- Nothing else was run.
