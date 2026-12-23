# Lane 04 (t_99e30ce9): parked, work in progress

Not the deliverable. Base 3307790714c3, theirs 8868ca718caa, conflict fingerprint matched (cfc9b604...).
Prepass tip read: 8bab25f6073c.

## Files done (all 7 resolved, no conflict markers, compile; review of the final text still open)
- gateway/run_busy.py, gateway/run_inbound.py, gateway/run_inbound_transcription.py,
  gateway/run_inbound_hooks.py, gateway/session_state.py
- tests/gateway/test_session_race_guard.py, tests/gateway/test_retry_replacement.py
- Extra edit (upstream's file, new to the fork, in no lane): tests/gateway/test_busy_voice_note_transcribed_once.py
  sets `runner.chat_queue_in_process = False`, because it covers the authority's durable queue.

## Choices to put in the ledger
- R3-5: upstream's process sweep on /stop (dccbdaf9263) not taken in run_busy `_busy_stop_command` and the
  pending-setup stop in run_inbound.
- A message that cancels a clarify forces an interrupt only when the chat is NOT on the fork's in-process queue;
  otherwise the chat's busy mode applies. This departs from upstream 177dbc1bcbf.
- Internal wakes: no sender label, no @-reference expansion, and they do not clear the turn origin when steered.
- /steer with media queues the message through `_busy_enqueue_prompt`.
- `_enrich_inbound_voice` moved to run_inbound_transcription (upstream's place) with the fork's /stop hand-off,
  diagnostics and inbound record. `ClipMemo` keeps (transcript, note) pairs plus the fork's per-clip records.
- `transcribe_one_clip` is a module function (upstream's mention gate calls it) with the fork's retry logic.
- session_state: legacy dict views kept for the fork's tests. `TurnLeaseTokenView` and
  `legacy_lease_token_property` dropped as upstream did; fork gateway/run.py and test_turn_lease.py still use them.
- Dropped with upstream: `/egress` handlers, `approval_input_words`, `_SLASH_CONFIRM_*`, `_hm_cmd_moa` (now a mixin).

## FOLLOWUPs found so far (other lanes' files)
- gateway/run_goals.py (39): `_post_turn_hooks_after_delivery` must accept `stop_epoch` and pass it on to
  `_run_post_turn_hooks`; run_inbound passes it.
- gateway/run_agent_cache.py (32): `_release_running_agent_state` must release through the fork's
  `mark_release_queued` + `self._release_active_session_lease`, not upstream's `release_soon`, or a lease is released twice.
- gateway/run.py (32): `_BusySteerOutcome` needs `demoted_for_startup_resume: bool = False`; drop
  `_turn_lease_tokens = legacy_lease_token_property()` and that import; keep `_maybe_orphan_menu_reply`.
- hermes_cli/goals (now a package): `is_goal_synthetic_text` must exist; run_busy imports it.
- gateway/slash_commands.py (05): `_handle_stop_command` must not take upstream's process sweep (R3-5).
- gateway/queue_mgmt.py: classify the new reset reason `handoff_moved` (gateway/run_topics.py:245).

## Tests run
Other lanes' files were on upstream's side or on a local stand-in, never committed. Not a merged-tree result.
- Green on the last run: test_session_race_guard 10, fork canary queue contract 33, test_inbound_sender_prefix_brackets 7,
  test_busy_session_ack 14, test_busy_slash_after_stop 3, test_busy_voice_note_transcribed_once 5 (with the edit above),
  test_busy_voice_interrupt_before_stt 3, test_compression_hold_per_attempt 37, relay/test_wire_voice_media 10.
- test_retry_replacement: 11 passed, 7 failed. The reds need the rewind code of session_transcript / hermes_undo
  (`hermes_state_rewind` is gone).
- test_busy_boomerang 15 of 16; the last red stopped in a missing fork name in agent/message_sanitization.py.
- Red, NOT classified: test_abandoned_turn_process_cleanup (2 failed; the fork's version passes 15/15 on the base),
  test_deferred_settings, test_depth_cap_internal_wake_survives, test_queue_release_real_adapter,
  test_messaging_slash_command_fifo, test_person_first_drain, test_person_first_pick_paths,
  test_internal_event_pin_wiring, test_google_chat, test_inbound_record, test_choice_picker, test_fast_command,
  test_goal_no_self_chain, test_kanban_wake_coalescing, test_kanban_wake_release_log, test_local_viewer_events_turn,
  test_drain_active_work_report, test_gateway_queue_mgmt, test_async_delegation_receipt_hygiene,
  test_boomerang_wake_child_detached. Most stop at another lane's missing name, but a fault of this lane is not ruled out.
- Not run: the files after test_person_first_pick_paths in the 83-file list (voice STT, steer, stop, wake budget and others).

## Left to do
1. Classify the reds above, run the rest of the list, fix what is this lane's.
2. Prove R3-5 with a test (a /stop leaves an earlier turn's process running).
3. Check for duplicated names, answer the registry rows, write lane-04.md and lane-04.json.
4. Make the ONE commit on 3307790714c3 as `parity/s3/lane-04` (without this NOTES file), push, hand back.

Workspace on msa2-1: /Volumes/fleet-scratch/workspaces/default/t_99e30ce9 (repo = staged merge plus stand-ins,
lane = this branch, venv, t.sh, overlay*.py, sel1.txt, r1 = logs).
