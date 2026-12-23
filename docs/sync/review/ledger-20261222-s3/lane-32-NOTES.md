# Lane 32 (gw-run), card t_13ee55f7: WIP, parked by the operator 2026-12-23

Not a finished lane. Plain commit on 3307790714c3. The tree does not import by itself: the resolved files need the
staged merge with 8868ca718ca around them.

## Files done (first pass: no markers, all compile)
All 17 lane files: gateway/{run,run_startup,run_bootstrap,run_agent_cache,display_config,control_socket,
run_config_loaders,run_runtime_init,code_skew,config_loader,run_adapters,run_plugin_injection,status}.py and
tests/gateway/test_{custom_provider_request_overrides,display_null_turn_wiring,gateway_command_dispatch_minimal,
profile_resolution}.py.

Extra edits (nobody owns them; upstream moved logic there and the fork delta was carried in):
- gateway/run_startup_liveness.py: load-starvation hold, pre_exit and pre_exit_report
- gateway/run_restored_delivery.py: resume-request dropbox, unknown-reason warning, F2-aware restart-loop breaker
- gateway/control_dispatch.py: fork handler behaviour from control_socket.py
- hermes_cli/process_bootstrap.py: upstream's terminal_env, dotenv and safe-worker snapshot; the CJK bridge is dropped (R3-4)

## Left to do
1. Tests. No behaviour is proven yet, see below.
2. gateway/run.py: pyflakes reported GATEWAY_SERVICE_RESTART_EXIT_CODE and _startup_restore_drain_timeout_secs as
   redefined. Neither parent has that warning. Not looked at.
3. Slice 2 follow-ups: re-check `await record_startup_async()` (run_bootstrap.py now runs the sync record through
   asyncio.to_thread) and the wake handler in the control socket (tests/gateway/test_control_socket_wake.py).
4. R3-5: _interrupt_and_clear_session keeps background units on /stop; the test has not been run.
5. Per-file checks 2 to 7 of the brief, the 17 registry rows, then lane-32.md, lane-32.json, and one commit on
   parity/s3/lane-32.

## Needed from other lanes
- lane 27: AGENT_NOTIFY_MODES and normalize_agent_notify_mode in terminal_backends/process_registry.py
  (gateway/run.py imports them from there)
- lane 06: acknowledge_event_outbox, enqueue_pending_outbox, recover_async_delegations and
  complete_event_delivery_with_retry in agent/subagents/background.py
- to check: gateway/outbound/send.py and gateway/run_notifications.py use _parse_session_key from gateway.run

## Tests run (test-gate --local, msa2-2, on a scaffold that imitates the other lanes)
- test_profile_resolution: 14 passed
- test_custom_provider_request_overrides: 3 passed, 2 failed (TurnContext has no `moa_config`)
- test_gateway_command_dispatch_minimal: 8 passed, 3 failed ('object' not callable in _hmwa_resolve_session)
- test_display_null_turn_wiring: 3 passed, 1 failed (agent has no `daybreak_surface`)
The failing frames seen are in files of other lanes, but no failure has been classed. Two runs over about 600 related
files were stopped early; the scaffold was wrong, so their results mean nothing.

## Resume
Rebuild the staged merge, copy these files in, then use the scripts in the card attachment lane32-tools.tgz.
setup_up.sh builds the scaffold (upstream's file plus fork-only units). It last stopped at
agent/model_metadata.py, NameError _LazyUrlToProvider. The scripts hold absolute paths of the first workspace.
It takes gateway/session_state.py from parity/s3/lane-04-wip.
On hosts with 256 threads, limit gateway tests to 16 cores (operator note).
