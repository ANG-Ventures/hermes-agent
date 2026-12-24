# Slice 3, lane 32 (gw-run), card t_13ee55f7

Base 3307790714c3, merged with 8868ca718caa. Conflict fingerprint cfc9b604f4d8 matched the brief. 17 files, 58 hunks, all resolved. 8 extra edits. The commit is not buildable alone.

## Files

| File | Choice | Why | Residual risk |
|---|---|---|---|
| `gateway/run.py` | both, function by function | upstream's moves are followed (media append, status filter, key parser, paste sweep, Teams wiring gone); fork delivery, resume, route and hygiene code repointed to the new packages; executor work goes through upstream's `run_pool_io` and `GATEWAY_POOLS` with the fork's pool timing and size cap | largest file, few turn-level tests could run |
| `gateway/run_startup.py` | both | upstream's one-claim-per-interruption resume and off-loop checkpoint recovery; fork resume modes, wake kind, crash-left rules, goal idle watcher, checkout admission kept | resume tests blocked by lane 34 |
| `gateway/run_bootstrap.py` | both | upstream split `start_gateway`; the fork's boot preload, vault mask, console-loss page, cron dispatch gate, script lane and spawn hook sit in the new functions; startup record stays off the loop (slice 2 lane 05); wake verb kept | none known |
| `gateway/run_agent_cache.py` | both | upstream's durable stop snapshot, setup cancel and finally-release; the fork's /stop rules inside it: background units keep running (R3-5), queue hold, durable marker, stage clock | blocked by lane 34 for real-store tests |
| `gateway/display_config.py` | both | upstream tries each configured value in turn (8530c8956a7); the fork's channel tier is first in that list | none known |
| `gateway/control_socket.py` | both | upstream's request dispatcher replaces the fork's own pool; the fork's request handlers and wake client kept | none known |
| `gateway/run_config_loaders.py` | both | upstream's serving-profile channel config; fork route kwargs and queue switch kept | the chain rewrite needs FOLLOWUP lane 20 |
| `gateway/run_runtime_init.py` | both | upstream's pool table and prompt counter; fork state kept | none known |
| `gateway/code_skew.py` | both | fork `record_preload` kept | none known |
| `gateway/config_loader.py` | both | fork admission and starvation keys plus upstream's `session_store_max_age_days` | none known |
| `gateway/run_adapters.py` | both | upstream's Relay replay and degraded code; fork wiring kept; `_adapter_may_heal` is now upstream's in run_adapters_recovery.py | none known |
| `gateway/run_plugin_injection.py` | both | upstream's prepared authorization and event reuse; fork wake kind and name kept | blocked by lane 34 |
| `gateway/status.py` | both | fork boot id and upstream's pid namespace in one record | none known |
| `tests/gateway/test_custom_provider_request_overrides.py` | both | fork capability gate patch; two fork cases kept | none |
| `tests/gateway/test_display_null_turn_wiring.py` | both | stub names of both sides | none |
| `tests/gateway/test_gateway_command_dispatch_minimal.py` | both | upstream's new topic cases get the stubs the fork's /stop gate and re-delivery check need; thread hops of those checks are not counted | none |
| `tests/gateway/test_profile_resolution.py` | upstream | the fork never changed the two removed cases | none |

Extra edits (no lane owns them):
- `gateway/run_startup_liveness.py`: load-starvation hold, pre_exit and pre_exit_report, moved from run_startup.py.
- `gateway/run_restored_delivery.py`: resume-request dropbox, unknown-reason warning, breaker that names its owner, moved from run_startup.py.
- `gateway/control_dispatch.py`: a pool of its own for the wake verb. The fork's cap of 4 threads is dropped, like the other pools there; upstream's lifetime test refuses a cap.
- `hermes_cli/process_bootstrap.py`: upstream's shared terminal env map, launch-home dotenv rule and safe-worker config snapshot, put into the fork's start-path module. All old terminal keys are covered except `singularity_image` (removal accepted in slice 2).
- `gateway/boot_preload.py`: 11 new first-party packages, so row 76 covers them. `tests/gateway/test_boot_preload.py`: `tui_gateway.entry` is listed as not preloaded.
- `tests/gateway/env_write_allowlist.txt`: 17 new upstream write sites with a reason, 6 dead rows removed.
- `tests/gateway/test_stop_marker_fast_lookup.py`: the store stub gets `snapshot_stop_targets`.

## Names not kept
Method: AST comparison of every function, class, method and module constant against base, fork and upstream, then of each function body; 1 lost upstream change was found and restored (`_resolve_runtime_agent_kwargs(target_model=)`, which run_turn_prepare.py calls).
- Moved by upstream, fork text unchanged: `_status_template_to_regex` (run_status_filter.py), `_collect_auto_append_media_tags`, `_collect_history_media_paths` and their constants (run_media_append.py), `_parse_session_key` (gateway.session.parse_session_key), `_housekeeping_paste_sweep` (run_housekeeping_disk.py), `_adapter_may_heal` (run_adapters_recovery.py).
- Moved, fork text changed: `_apply_fallback_chain_to_agent` (hermes_cli/fallback_config.py, FOLLOWUP lane 20).
- `moved_functions` row `_configured_display_value`: carried into `_configured_display_values`; `_channel_display_value` became `_channel_display_values`.
- Fork pool replaced by upstream's dispatcher: `_run_handler`, `_HANDLER_WORKERS`.
- Fork start-path module holds them, not run.py: `_AGENT_ENV_BRIDGE`, `_SESSIONS_ENV_BRIDGE`, `_DISPLAY_ENV_BRIDGE`, the four `_bridge_*` functions, `_load_bridge_config`, `_home_elsewhere` (local `home_elsewhere`), `_start_gateway_resolve_terminal_cwd` (`apply_start_env`). `_cron_tick_profile_homes` is imported from cron/scheduler_ownership.py. run.py still exports the bridge names.
- `_TERMINAL_ENV_MAP`, `_bridge_terminal_config_to_env`: replaced by hermes_cli/terminal_env.py.
- Dropped with their subject, fork text unchanged: Teams pipeline names (R3-4), `_windows_pipe_exchange`, `_gateway_session_db_inner`, `_HOUSEKEEPING_MAX_WORKERS`, `_PROFILE_ID_KEY_RE`, `_PROFILE_LABEL_RE`, `_obligation_adapter`, `_handoff_home_is_dm`, `_schedule_planned_restart_replay` (`_schedule_restart_notice_replay`), seven legacy dict views that no product code reads.
- pyflakes: `GATEWAY_SERVICE_RESTART_EXIT_CODE` and `_startup_restore_drain_timeout_secs` are redefined in run.py. The fork parent has both already; left alone.
- Already on the fork parent, left alone: `_deliver_async_delegation_group_in_scope` in run.py has no caller and would fail if called (missing staticmethod, unknown `receipt_batch`).

## Checks
- Zero conflict markers (all four tokens) in all 25 files; every Python file compiles; no function or test name is defined twice beyond what a parent has.
- Clean-file importers: every name in `fork_names_clean_files_import_from_your_files` exists. `_reconnect_backoff` fits its caller in run_adapters_recovery.py.
- Imports and call signatures of the 13 gateway files were checked against the newest branch of every other lane. Open points are the FOLLOWUP lines.

## Registry features
Code presence was compared with the fork parent. A test is named only where it ran.
- 1 wake headers: `wake_kind` kept in run_plugin_injection.py (plugin) and run_startup.py (restart). Tests blocked by lane 34.
- 3 chat pins, 26 and 27 route and effort announcements, 20 /fast: fork code kept in run.py, run_agent_cache.py, run_config_loaders.py. test_turn_request_overrides green.
- 5 restart exit codes, 6 hygiene announce: unchanged fork code in run.py. No test run.
- 17 /undo and /redo, 52 lease flush window: draining-turn capture and lease code kept in run_agent_cache.py. Tests blocked by lane 34.
- 18 /branch: thread context pin code kept in run_agent_cache.py. 19 /merge: nothing of it in these files changed.
- 43 dead writer's platform entries: status.py code kept; test_status green (82).
- 69 command during /stop: the behaviour is in lane 04's files; test_busy_slash_after_stop 2 of 3 green.
- 70 stop stages and marker: test_stop_marker_fast_lookup green. 71 cancel off the loop, fails open: test_stop_survives_delegation_lock_timeout green.
- 76 boot preload: test_boot_preload green; a real preload imported 4,045 modules, 1 failed (tools.mixture_of_agents_tool, lane 50).
- 78 in-process chat queue: switch and attribute kept. No test run here.

## Fork behaviour and the test that guards it
- resume-request dropbox: test_resume_requests. Unknown-reason warning: NO-GUARD run.
- starvation hold: test_liveness_starvation_hold. Watchdog pre-exit record: NO-GUARD found.
- /stop leaves background units and processes: test_stop_keeps_background_delegations, test_stop_keeps_chat_processes (each has one case blocked by lane 34).
- channel display tier: test_display_config. Turn pool timing and isolation: test_executor_pool_isolation, test_turn_executor_reuse.
- start-path env in one module: test_env_write_sites, test_restart_config_bridge_call_site.
- wake verb over the control socket: test_control_socket_wake (blocked), test_control_wake_dead_home_outcome.
- NO-GUARD: vault mask start, console-loss page, spawn hook and script-lane delegation in their new places in run_bootstrap.py. Not searched for beyond the files run here.
- NO-GUARD: wake pool separate from the identify pool, as a unit test.

## FOLLOWUP
- FOLLOWUP: hermes_cli/fallback_config.py (lane 20) apply_fallback_chain_to_agent: carry the fork delta that sat in GatewayRunner._apply_fallback_chain_to_agent: replace the `_rate_limited_until` check by `if getattr(agent, '_fallback_activated', False): from agent.fallback_wiring import restore_allowed; if not restore_allowed(agent, probe=False).allowed: return`. gateway/run_config_loaders.py now binds this function. Guard: tests/agent/test_fallback_policy.py line 1292 (red without it).
- FOLLOWUP: gateway/run_notifications.py (lane 39) _settle_durable_claim: lane-39-wip defines the name twice: upstream's staticmethod, then the fork's async method, which hides it. `_settle_durable_claims` calls `_settle_durable_claim_sync`, which no longer exists, and upstream's `_ledger.settle_claims(self._settle_durable_claim, ...)` would get a coroutine. Keep upstream's static function and route the fork's callers through `_ledger.settle_claims`, or rename the static one to `_settle_durable_claim_sync` and pass that to the ledger.
- FOLLOWUP: gateway/outbound/send.py (lane 42) session-key fallback in the bare-target resolver (line 181 of lane-42-wip): import `parse_session_key` from gateway.session instead of `_parse_session_key` from gateway.run, which is gone. The import sits in a try/except, so today it fails silently and the origin chat is not found. Return shape: same dict, plus scope_id for Slack.
- FOLLOWUP: gateway/run_notifications.py (lane 39) any fork text that still imports `_parse_session_key` from gateway.run: use gateway.session.parse_session_key (lane-39-wip is already clean)
- FOLLOWUP: gateway/run_shutdown.py (lane 12) any fork text that still imports `_parse_session_key` from gateway.run: use gateway.session.parse_session_key (lane-12-wip is already clean)
- FOLLOWUP: agent/agent_init.py (lane 33) _SERVICE_TIER_OVERRIDE_KEYS: keep this fork constant: gateway/run_turn_prepare.py and gateway/run_turn_runner.py import it on every turn
- FOLLOWUP: agent/turn_finalizer.py (lane 38) emit_abandoned_session_ends, in_flight_turn_ids: keep both fork functions: gateway/run.py calls them at shutdown and from the watchdog pre-exit
- FOLLOWUP: gateway/session.py + gateway/session_persistence.py (lane 34) _seed_chat_model_pins, _find_session_key_conflict(entries=), _StoreLock: lane-34-wip is half merged here: the persistence file calls names and arguments session.py does not have. No SessionStore loads until fixed.
- FOLLOWUP: tests/gateway/test_stop_ends_background_delegations.py (lane 06) whole file: delete: it asserts upstream's wider /stop, which R3-5 refuses (lane 06 notes say the same). tests/gateway/test_stop_keeps_background_delegations.py is the fork's guard.
- FOLLOWUP: tests/gateway/test_stop_kills_chat_processes.py (lane none) whole file: delete or invert: upstream's test of /stop killing background processes, refused by R3-5. test_stop_keeps_chat_processes.py is the fork's guard.
- FOLLOWUP: tests/gateway/test_runtime_bootstrap_lifecycle.py (lane none) the two drain cases (lines 99 and 154): adapt: they assert that the drain withdraws adapter handlers; slice 2 lane 09 ruling 2 keeps them so a late message is spooled. To confirm with lane 12's final run_shutdown.py.
- FOLLOWUP: gateway/session_detached.py, gateway/session_local_recovery.py, tests that patch gateway.run._parse_session_key (lane none) : no action on the merged versions (clean). Docstring mentions only.

## OPERATOR-DECISION
None.

## Tests
Tree: the staged merge with the newest pushed branch of every other lane laid over it, upstream's side where a lane had none, and this lane's files. It imported at the first try. Run through the test gate on msa2-2, one process per file, HOME sandboxed, HERMES_HOME unset. The base was not run, so "red on the base too" is not claimed for any row.

| Test file | Result | Class of the reds |
|---|---|---|
| tests/gateway/test_auth_fallback.py | 1 passed |  |
| tests/gateway/test_control_socket.py | 23 passed |  |
| tests/gateway/test_control_socket_pause.py | 2 passed |  |
| tests/gateway/test_control_socket_peer_security.py | 7 passed |  |
| tests/gateway/test_control_socket_vectors.py | 35 passed |  |
| tests/gateway/test_control_wake_dead_home_outcome.py | 6 passed |  |
| tests/gateway/test_conversation_scope_funnel.py | 2 passed |  |
| tests/gateway/test_cron_profile_gate.py | 5 passed |  |
| tests/gateway/test_display_config.py | 11 passed |  |
| tests/gateway/test_display_config_unsupported_value.py | 20 passed |  |
| tests/gateway/test_executor_pool_isolation.py | 15 passed |  |
| tests/gateway/test_fallback_chain_reload.py | 2 passed |  |
| tests/gateway/test_fallback_chain_suspend.py | 1 passed |  |
| tests/gateway/test_housekeeping_profile_scope.py | 9 passed |  |
| tests/gateway/test_interrupt_keeps_parked_internal_wake.py | 4 passed |  |
| tests/gateway/test_loop_liveness_load_context.py | 3 passed |  |
| tests/gateway/test_loop_liveness_watchdog.py | 28 passed |  |
| tests/gateway/test_multiplex_lifecycle.py | 7 passed |  |
| tests/gateway/test_profile_resolution.py | 14 passed |  |
| tests/gateway/test_restart_config_bridge_call_site.py | 17 passed |  |
| tests/gateway/test_resume_requests.py | 11 passed |  |
| tests/gateway/test_runtime_bootstrap.py | 3 passed, 6 skipped |  |
| tests/gateway/test_runtime_provider_override_target_model.py | 2 passed |  |
| tests/gateway/test_shutdown_executor_quiesce.py | 9 passed |  |
| tests/gateway/test_status.py | 82 passed, 7 skipped |  |
| tests/gateway/test_turn_executor_reuse.py | 5 passed |  |
| tests/gateway/test_turn_request_overrides.py | 7 passed |  |
| tests/tools/test_terminal_config_env_sync.py | 1 passed |  |
| tests/agent/test_fallback_policy.py | 2 failed, 138 passed | lane 20 (FOLLOWUP, 1); 1 lint: agent/fallback_cooldown.py, a new upstream module, reads the cooldown fields directly, no lane named |
| tests/gateway/test_auto_continue_interrupted_turns.py | 11 failed, 11 passed | store handle is not a SessionDB (10), lanes 08 and 34; 1 stale: docs moved to apps/docs (R3-9) |
| tests/gateway/test_background_process_notifications.py | 2 failed, 29 passed | not settled: event source loses thread and user ids; code is in lane 39 and 34 files |
| tests/gateway/test_boot_preload.py | 13 passed |  |
| tests/gateway/test_busy_slash_after_stop.py | 1 failed, 2 passed | fork locale key missing in locales/en.yaml (lane 00, assembly) |
| tests/gateway/test_completion_executor_shutdown.py | 1 failed | not settled: claim not returned after shutdown; code is in lane 39 and 06 files |
| tests/gateway/test_control_socket_executor_lifetime.py | 5 passed |  |
| tests/gateway/test_control_socket_wake.py | 15 failed, 19 passed | lane 34 (14); 1: agent/session_persistence.py lacks write_user_row_content, no lane version yet |
| tests/gateway/test_custom_provider_request_overrides.py | 2 failed, 3 passed | lane 33: agent_init constant. 5 of 5 pass with it added locally |
| tests/gateway/test_deferred_restart_taxonomy.py | 49 failed, 12 passed | lane 34: the session store does not load |
| tests/gateway/test_display_null_turn_wiring.py | 4 failed | lane 33: same. 4 of 4 pass with it added locally |
| tests/gateway/test_env_write_sites.py | 15 passed |  |
| tests/gateway/test_fallback_cooldown_retention.py | 4 failed, 5 passed | lane 33 (3, pass with the constant); 1: test stub lacks _adapter_for_source, called from lane 41's run_turn.py |
| tests/gateway/test_gateway_command_dispatch_minimal.py | 11 passed |  |
| tests/gateway/test_liveness_starvation_hold.py | 1 failed, 19 passed | stale assert: the dump call now has file=, in gateway/shutdown_watchdog.py |
| tests/gateway/test_plugin_injected_turn.py | 22 failed | lane 34: the session store does not load |
| tests/gateway/test_plugin_injected_turn_person_controls.py | 5 failed | lane 34: the session store does not load |
| tests/gateway/test_preagent_setup_stop.py | 4 failed, 5 passed | lane 34: the session store cannot load, so the turn ends early (inferred from the reply text) |
| tests/gateway/test_restart_caller_handoff_semantics.py | 4 failed, 1 passed | store handle is not a SessionDB, lanes 08 and 34 |
| tests/gateway/test_restart_loop_guard_honest_verdict.py | 1 failed, 22 passed | store handle is not a SessionDB, lanes 08 and 34 |
| tests/gateway/test_resume_flag_roundtrip.py | 3 failed, 1 passed | hermes_state.SessionDB stand-in has no append_messages_batch (lane 08) |
| tests/gateway/test_resume_flag_stale_clear.py | 3 failed, 3 passed | lane 34: the session store does not load |
| tests/gateway/test_resume_interrupted_turns_always.py | 4 failed, 1 passed | store handle is not a SessionDB, lanes 08 and 34 |
| tests/gateway/test_runtime_bootstrap_lifecycle.py | 3 failed | 1 lane 34; 2 drain cases, FOLLOWUP |
| tests/gateway/test_stop_durable_recovery.py | 11 failed | lane 34: the session store does not load |
| tests/gateway/test_stop_ends_background_delegations.py | 2 failed | R3-5, delete |
| tests/gateway/test_stop_generation_races.py | 1 failed, 1 passed | test double makes snapshot_stop_targets async; called in gateway/slash_commands.py |
| tests/gateway/test_stop_keeps_background_delegations.py | 1 failed, 3 passed | lane 34: the session store does not load |
| tests/gateway/test_stop_keeps_chat_processes.py | 1 failed, 2 passed | lane 34: the session store does not load |
| tests/gateway/test_stop_kills_chat_processes.py | 3 failed | R3-5, delete |
| tests/gateway/test_stop_marker_fast_lookup.py | 2 passed |  |
| tests/gateway/test_stop_survives_delegation_lock_timeout.py | 2 passed |  |
| tests/gateway/test_turn_lease_flush_window.py | 6 failed, 3 passed | agent/conversation_loop.py lacks is_interrupt_placeholder, no lane version yet (5); 1 missing locale key |
| tests/gateway/test_undo_drain_guard.py | 8 failed | lane 34: the session store does not load |
| tests/gateway/test_user_stopped_never_resumes.py | 11 failed, 6 passed | store handle is not a SessionDB, lanes 08 and 34 |

Not run: every other test file that names these modules; the repair wave covers them.
