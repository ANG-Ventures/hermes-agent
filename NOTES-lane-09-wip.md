# Lane 09 (gw-runner) WIP, card t_136c6b1c

Not final: compiled, NOT TESTED. No pytest run has graded any of these files (first try died at import on other lanes' files).
Do not merge this branch. The final branch is parity/s3/lane-09, one commit, without this file.

## Files done (marker-free, python compiles)
- gateway/run_turn_runner.py, gateway/run_turn_progress.py, gateway/stream_consumer.py, gateway/stream_consumer_transport.py
- gateway/rich_sent_store.py, gateway/runtime_footer.py
- tests/gateway/test_runtime_footer.py, test_stream_consumer_wecom_native.py, test_unviewed_completion_notes.py
- tests/gateway/test_streaming_tts_gateway_regression.py: KEPT (fork version); fork test_turn_concurrency.py imports its helpers
- extra edits, files no lane owns: gateway/stream_consumer_ceiling.py, tests/gateway/test_telegram_sent_text_index_finals.py

## Files left
No conflicted file is left. Left to do: tests, name comparison against both sides, ledger lane-09.md, lane-09.json, final branch.

## Choices to carry into the ledger
- runner: upstream structure (turn-local pending fallback, abandoned-turn checks, clarify delivery, native media) with fork
  route origin, refuse_fallback, reasoning announce, fallback rebuild, resume disposition, steer reopen, secret redaction put back.
  runner._service_tier is no longer written per turn (upstream); the tier travels in turn_route.
- resume note: in-flight calls are read from upstream's evidence rows first, then ctx.history. Upstream's alternation repair
  drops unanswered calls from ctx.history, so the fork's note would have gone silent.
- _native_image_run_message: the still-current check now also guards upstream's audio/video buffer.
- turn_exit_reason was in the result dict twice after the merge (no marker); one copy removed.
- progress: wake header kept when upstream carries a flood-held remainder; "still inside" line removed from a closed bubble;
  reconnect repaint waits out a flood window. Status key is upstream's per-run key; route notices stay durable.
- stream consumer: fork keeps the trailing marker line per chunk and strips it once at turn end, also before a file handoff.
  Cards are masked before a split only when one is about to happen; draft/native frames stay unmasked for cards (t_abd83687).
- rich_sent_store: fork writer thread kept; record_async returns bool (queued); a failed write is logged by the writer thread.

## FOLLOWUP lines so far
- gateway/run_turn_prepare.py (lane 41): _resolve_session_agent_runtime must set the notice with set_pending_fallback, not
  runner._pre_agent_fallback_notice, and keep with_origin and refuse_fallback; _resolve_turn_agent_config keeps service_tier,
  origin, reasoning_config.
- gateway/turn_context.py, gateway/run_turn.py (lane 41): take upstream's bind_status_adapter and _status_adapter_pinned /
  _status_adapter_resolver (approval_transport reads both); keep mute_interim_messages, leftover_claimed.
- gateway/response_filters.py (lane 41): keep is_internal_silence_response, strip_internal_silence_marker_lines,
  is_machinery_display_kind, internal_short_note_words, route_notice_muted, lifecycle_notice_muted.
- agent/subagents/progress.py (lane 49): keep renders_failure_notice; run_turn_progress imports it from there.

## Run 2 (msa2-2), parked by the operator before any test ran
- Files done: all 10 lane files + 2 extra edits, UNCHANGED since run 1. Files left: none.
- Tests run: NONE. No pytest run has graded these files yet.
- Checked in run 2: merge fingerprint cfc9b604... matches; ruff F821/F811/F823 clean on the 11 changed .py files;
  gateway.run_turn_runner, run_turn_progress, stream_consumer, stream_consumer_transport, rich_sent_store, runtime_footer import
  in a scratch tree filled from the other lanes' -wip branches.
- Still failing: `import gateway.run`. It is lane 32's file and has no wip branch; the scratch copy needs
  legacy_lease_token_property, which gateway/turn_lease.py no longer exports there.
- Scratch tools (never commit): attached to the card as lane09-scratch.tgz. Order, inside the staged merge:
  scafA.py, uv sync, scaf4.py, autostub.py <modules>, fix821.py (then delete its three `from evals...` imports), patchgw.py
  (then set `fb = bool(_paf._PENDING_FALLBACK.get()[0])` in it), upstream's side for agent/turn_context.py,
  agent/conversation_loop.py, gateway/run_startup.py, gateway/run_notifications_update.py. Refetch parity/s3/* first: a pushed
  lane 32 or 41 file replaces the stand-in.
  In gateway/run_turn.py (lane 41) the scratch copy still has quiet_chrome, _api_text and session_id undefined.
- testfiles.txt in the archive lists 273 test files that name these modules.
- Left: tests, name comparison, ledger lane-09.md, lane-09.json, single final commit on parity/s3/lane-09 (without this file).
