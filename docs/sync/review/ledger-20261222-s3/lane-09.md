# Lane 09 (gw-runner), card t_136c6b1c

10 files / 46 hunks resolved, plus 2 extra edits in files no lane owns. Staged-merge fingerprint cfc9b604... matched the brief in runs 1 and 2.
Most tests could not run: see Tests. The runner and the stream consumer have NOT been executed by any test.

## Files

| File | Choice | Residual risk |
|---|---|---|
| gateway/run_turn_runner.py | Upstream structure (turn-local pending fallback, abandoned-turn checks, clarify delivery, native media). Fork put back: route origin, refuse_fallback, reasoning announce, fallback rebuild, resume disposition, steer reopen, stale-turn gate, drain withdraw, secret redaction | Highest of the lane: calls lane 41's resolver signatures; not run |
| gateway/run_turn_progress.py | Upstream's flood handling and per-run status key. Fork put back: wake header, "still inside" line, reconnect repaint, route-notice outbox, card masking, safe-restart detection | Flood carry-over and wake header meet in _reset_progress_bubble; not run |
| gateway/stream_consumer.py | Upstream's settled-text redaction and message ceiling. Fork put back: internal-turn hold, human engagement, adapter resolver, withdraw, turn-final marker strip, card masking before a split | Marker strip happens once at turn end, not in the display cleaner as upstream does |
| gateway/stream_consumer_transport.py | Upstream, plus card masking on edit and first send, and a None-adapter guard in the native seed | Native and draft frames stay unmasked for cards (accepted limit, t_abd83687) |
| gateway/rich_sent_store.py | Fork's writer thread kept; upstream's bool results and shared JSON reader taken | record_async returns True for "queued"; a later failed write is logged by gateway.rich_sent_store, not by the adapter |
| gateway/runtime_footer.py | Both: fork fields, upstream's photo-caption footer | none known |
| tests/gateway/test_runtime_footer.py | Fork file; the 2 cases upstream deleted are dropped | none known |
| tests/gateway/test_stream_consumer_wecom_native.py | Upstream's file, byte for byte | none known |
| tests/gateway/test_unviewed_completion_notes.py | Upstream's file, lost-acknowledgement cases adapted to the fork's settlement path | not run |
| tests/gateway/test_streaming_tts_gateway_regression.py | UD: KEPT. tests/gateway/test_turn_concurrency.py (fork) imports its helpers. Identical to 3307790714c3, so the commit shows no diff for it | not run |
| gateway/stream_consumer_ceiling.py (extra edit) | Upstream's new file plus one line: strip the closing NO_REPLY line before a file handoff | not run |
| tests/gateway/test_telegram_sent_text_index_finals.py (extra edit) | Upstream's new test; the failed-write case waits for the writer thread's log line | needs lane 40's adapter |

## Decisions

- runner._service_tier is no longer written per turn (upstream); the tier travels in turn_route.
- Resume note: unanswered calls are read from upstream's stored-row evidence first, then ctx.history. Upstream's alternation repair drops them from ctx.history, so the fork's note would have gone silent.
- _native_image_run_message: the still-current check also guards upstream's audio and video buffer.
- turn_exit_reason was in the result dict twice after the merge, with no marker; one copy removed.
- Reconnect repaint waits out a flood window. The "still inside" line is removed before a bubble is closed. Route notices stay durable.
- agent/subagents failure test: the fork's renders_failure_notice, imported from its new home agent.subagents.progress.

## Names gone from the fork's side, all accounted for

- TurnRunner._stamp_segment: per upstream's comment, publish_execution now stamps reply frames.
- _viewer_status_kind: now agent.conversation_compression.compaction_status_kind.
- _attach_session_title_callback.republish: now the async publish() on the owner loop.
- rich_sent_store._load: now utils.read_json_or_empty.
- test_home_relative_cwd_collapses_home, test_resolve_platform_override_wins: upstream-authored (e123f4ecf0f), deleted upstream.
- wecom tests test_capable_adapter_resolves_to_native, test_segment_break_no_extra_finalize, test_eager_seed_failure_degrades_to_buffer_only: absent upstream; they reached the fork through parity merge 4bbad92dbf. The _wait_until helpers became tests.waiting.async_wait_until.
- Missing from upstream's side: 5 names, all in test_runtime_footer.py. The fork's file has its own latency cases (shapes, in a footer line, None skipped) and a byte-stability section. NOT covered there: a negative duration, and 0.0 seconds rendering "<1s" through the footer.

## Fork behaviour carried, and the test that names it

These tests were found by searching for the names. None was shown to go red without the behaviour, and unless listed under Tests none was run.

- Wake header: fork_canaries/test_fork_canary_wake_kind_headers, gateway/test_wake_progress_header
- Reconnect repaint: gateway/test_progress_bubble_reconnect
- "Still inside" line: gateway/test_inflight_tool_status
- Route-notice outbox and mute: gateway/test_route_notice_redelivery, test_route_notice_alerts_mute
- Background-review mute in the alerts channel: gateway/test_bg_review_alerts_channel_mute
- Fallback tier keys: gateway/test_fallback_tier_cached_reuse, test_fallback_tier_bounded_overlay
- Rebuild and return announce, served route: gateway/test_reinit_recovery_announce, agent/test_fallback_policy
- Resume disposition and in-flight calls: gateway/test_resume_inflight_guidance
- Persistent reasoning runs on its primary only: gateway/test_reasoning_persistent_run_sync
- Chat pin mismatch notice: gateway/test_chat_model_pins, test_route_change_turn_contract
- Steer reopen and close: agent/test_steer_turn_closed, gateway/test_queued_followup_steer_refs (also names stale_run_generation)
- Drain-interrupted turn publishes nothing: gateway/test_stream_drain_interrupt_publishes_nothing
- Internal-turn hold, human engagement, marker strip: gateway/test_stream_consumer_silence
- Adapter resolved after a reconnect: gateway/test_reconnect_output_consumers
- Card masking: agent/test_redact_cards
- Post-compaction footer figure: gateway/test_stale_prompt_tokens_readers
- compacted_during_turn for /goal: gateway/test_goal_continuation_turn_effect
- Idle-gap anchor: gateway/test_idle_compaction_gateway_gap
- Commentary send mark: gateway/test_commentary_send_kind
- Writer thread: gateway/test_rich_sent_store_off_loop

NO-GUARD: mute_interim_messages check in _setup_stream_consumer; no test file mentions the name.
NO-GUARD: new in this merge, no test written: "still inside" line removed from a closed bubble that owes a flood edit; repaint waiting out a flood window; marker strip before a file handoff.

## Registry features

- Row 1 (wake headers), 42 (internal silence), 46 (resume disposition), 25 (footer fields), 26 and 27 (route and reasoning announces), 3 (chat pins), 45 (platform message id): fork code is in the resolved files. Row 25's canary passed; the others are not proved by a run.
- Row 51 (/goal turn effect): this lane carries compacted_during_turn and turn_exit_reason only.
- Row 5 (restart exit codes): this lane carries only the safe-restart self-detection in progress_callback.
- Rows 6, 17, 18, 19, 20, 39, 70, 76 list these files through a shared file set. Row 20's service tier travels in turn_route. I made no separate check for the rest.

## FOLLOWUP (full text in lane-09.json)

- FOLLOWUP: agent/agent_init.py (lane 33) needs _SERVICE_TIER_OVERRIDE_KEYS kept. Without it every turn fails with ImportError.
- FOLLOWUP: gateway/run_turn_prepare.py, turn_context.py, run_turn.py, response_filters.py (lane 41): keep the signatures and names listed; all are in lane 41's wip e613b8b8.
- FOLLOWUP: agent/subagents/progress.py (lane 49): keep renders_failure_notice; in its wip2.
- FOLLOWUP: gateway/kanban_watchers.py (lane 12): keep _needs_input_channels; in its wip.
- FOLLOWUP: gateway/platforms/base.py (lane 42): keep mark_commentary_send; in its wip.
- FOLLOWUP: hermes_constants.py (no lane): check reasoning_label survives; its loss is silent.

OPERATOR-DECISION: none open.

## Checks (run 3, msa2-1)

- Conflict markers, all four tokens: 0 in all 12 files. All 12 compile. lane-09.json parses.
- Duplicate function, class or test names inside a file: none (GatewayStreamConsumer.adapter appears twice as property and setter, as on the fork).
- Names against both sides: the list above is complete for functions, classes, methods and module constants.
- First-party imports of the 11 changed files, resolved against the wip branches of lanes 32, 41, 49, then upstream, then the base: every name found except those in FOLLOWUP. agent/primary_auth_fallback.py could not be read (HTTP 429), so attach_primary_auth_failure is unchecked.

## Tests

Tree: the base 3307790714c3 with this lane's files laid over it, NOT the staged merge. One file per process, plain pytest in a uv-synced venv, sandbox HOME, HERMES_HOME unset, 16 cores, not through the test gate. Under the 01:20 ruling nothing was scaffolded.

| Test file | Result | Class of the reds |
|---|---|---|
| fork_canaries/test_fork_canary_runtime_footer_fields.py | 17 passed (system test venv) | |
| gateway/test_rich_sent_store_off_loop.py | 2 passed | |
| gateway/test_runtime_footer.py | 55 passed, 9 failed | all 9: importing the runner needs turn_trace_begin from agent/stream_diag.py, an upstream name the base lacks |
| gateway/test_inflight_tool_status.py | 13 passed, 8 failed | all 8: same import |
| gateway/test_stale_prompt_tokens_readers.py | 8 errors | same import |
| gateway/test_telegram_sent_text_index_finals.py | 5 failed | expected on the fork's old Telegram adapter; with lane 40's adapter it stops at an import from gateway/platforms/_shared.py. Not proved |
| gateway/test_runtime_footer_session_reasoning.py, test_unviewed_completion_notes.py, test_streaming_tts_gateway_regression.py | not collected | same turn_trace_begin import |
| gateway/test_stream_consumer_wecom_native.py, test_stream_consumer.py, test_telegram_rich_messages.py | not collected | agent.redact_phone_policy, an upstream module the base lacks |
| gateway/test_turn_concurrency.py | not collected | tried only in a venv without dotenv; not retried |

Not run: every other test that names these modules (273 files listed in the card attachment lane09-scratch.tgz, testfiles.txt). They are for the repair wave.
