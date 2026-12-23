# Lane 10 (t_92fc7d7b) WIP notes, 2026-12-23. Host shutdown; not the final ledger.

Base 3307790714c3, merged with 8868ca718caa (fingerprint cfc9b604f4d8, matched). Prepass tip 8bab25f6073c: lane entry unchanged.

## Done
All 19 lane files are resolved: no markers, Python compiles, names compared with both sides.
Edited files nobody owns (`extra_edits`):
- hermes_cli/subcommands/_registry.py: fork subcommands worktree-cache and delegation-unit (hidden, last).
- hermes_cli/chat_launch.py: resume title goes through hint_value (moved from main_tui_launch.py).
- hermes_cli/cli_abandoned_turn.py: _carry_route_known (moved from cli_chat_turn_mixin.py).
- tests/gateway/test_cpa_fast_command_wire_agree.py, tests/gateway/test_pre_agent_rung_tier.py, tests/hermes_cli/test_oneshot_reasoning_and_tier.py: only the cases that call the removed oneshot._run_agent are dropped.
- tests/hermes_cli/test_cli_retired_model_rewrite.py: repointed to launch_gateway_chat.

Deleted: tests/hermes_cli/test_session_recap.py (subject gone, 579eca45fa9; the fork had changed blank lines only), tests/hermes_cli/test_oneshot_chat_identity.py and tests/hermes_cli/test_oneshot_sigterm_blackbox.py (they test only the removed in-process -z runner).

## Choices for the ledger
- oneshot.py: upstream's file plus served_model and service_tier_served in the usage report. _run_agent, _LIVE_AGENT, live_agent and main.py's _run_and_exit_oneshot plus its SIGTERM recorder are dropped (936f3465f82): the base already sent -z through launch_gateway_chat, so nothing reached them. Workers use `chat -q` (kanban_db_dispatch.py), not this file.
- cli_config_load.py: upstream's. The fork-only keys of _cli_config_defaults are all in the fork's DEFAULT_CONFIG (browser.record_sessions, browser.camofox.*, code_execution.max_parallel_tool_calls, delegation.resume_on_restart): lane 03 must keep them. Unset delegation.max_iterations in the classic CLI goes from 45 to the config default (fork 250). The cjk_fts env carrier goes with the tokenizer (R3-4).
- cli_agent_setup_mixin.py: in-process kanban worker, card pin refusal and persistent-trial refusal kept; upstream's allow_fallback added to the fallback condition; viewer callbacks only when not in_process.
- cli_commands_mixin.py, cli.py: fork browser_* probes kept (R1); upstream's browser package used for browser_exec cleanup.
- cli_single_query.py: steers are reported before the failed-turn worker exit.
- main.py: the `gateway service-status` probe runs before the worker grant claim; a duplicated _apply_process_env_files() call removed.
- cli_info_mixin.py: the fork's route-gated /fast availability kept.
- test_cli_init.py, test_cli_prefix_matching.py: fork-added cases kept; unchanged base cases go as upstream decided.

## Draft FOLLOWUP lines (other lanes)
- agent/subagents/background.py (lane 06): define complete_event_delivery_with_retry (hermes_cli/cli_process_notifications.py imports it there).
- gateway/run_turn_runner.py: _LEDGER_PASSTHROUGH_KEYS lacks served_model and service_tier_served. Check whether -z --usage-file writes null for them; the base has the same key list gap.
- hermes_cli/setup_quick.py:290, agent/fork_ext/tool_gate.py:102 and hermes_cli/kanban_db.py:45 import root toolsets; repoint to tools.toolsets. The kanban_db.py one raised ImportError in tests.

Draft OPERATOR-DECISION: /reasoning persistent. The fork's session-only App Server trial is kept and runs first, so upstream's persistent_rejection is unreachable for that word, and the usage line may offer the word on a direct OpenAI route the fork refuses.

## Left
1. Tests. Passed: test_cli_prefix_matching 14; test_cli_force_redraw 27; test_cli_init 51 (1 skipped). test_cli_interrupt_ack_race: 4 passed, 2 failed on `_offline_paths` in hermes_cli/sqlite_safe_read.py, a fault of my test scaffold; NOT re-run since I fixed that.
2. The run over 204 files naming lane modules stopped early. Red and NOT classed yet: tests/agent/test_bedrock_ultrafast.py (5), test_compaction_inflight_restatement_display.py (2), test_in_place_preflight_rewind.py (3), test_openai_ultrafast.py (15), test_tool_executor_checkpoint_paths.py (1 error), tests/cli/test_kanban_signal_blackbox_turn.py (3 errors). The four edited test files have no recorded result.
3. In-process kanban worker: prove `_init_agent` builds an agent with persistence= from the hermes_state stand-in.
4. Final lane-10.md, lane-10.json, then branch parity/s3/lane-10 as one commit on 3307790714c3 without this file.

Scaffold tip: the brief's scaffold.sh gives whole upstream files, and tests/hermes_cli/conftest.py then fails on kanban_db._worker_processes. Re-merge hermes_cli/kanban_db*.py, model_switch*.py, providers.py, cron.py, agent/{usage_pricing,turn_finalizer,delegation_context}.py and gateway/run_config_loaders.py with `git merge-file --ours`, keep upstream's tests/conftest.py, and repoint kanban_db's toolsets import. On ci-box and gpu-box pin runs to 16 cores with TOKIO_WORKER_THREADS=8.

## Run 2 (2026-12-23, msa2-1), parked by the operator before finishing
No lane file changed in this run; the 19 files and the extra edits above stand as they were. Merge fingerprint matched again.
Files left to resolve: none. Left: tests, lane-10.md, lane-10.json, the final branch.

Test results in a better scaffold (other lanes' wip branches laid over the staged merge, `t92-scaffold.tgz` on the card):
- test_cli_prefix_matching 15 passed; test_cli_force_redraw 27 passed; test_cli_init 51 passed, 1 skipped (Windows only); test_cli_retired_model_rewrite 12 passed; test_oneshot_reasoning_and_tier 6 passed.
- test_cli_hint 134 passed, 1 failed. All 8 session-title cases pass, so lane 08's note about chat_launch.py is answered by this branch. The red one, test_the_live_checkout_block_message_names_a_clonable_path, imports tools.self_repo_guard, which moved to approval.detection.self_repo_guard: repoint it (lane 08 edits this test file, lane 13 owns the module).
- test_cli_interrupt_ack_race 4 passed, 2 failed (test_chat_multimodal_note_persists_clean_input_once, test_close_waits_for_atomic_cli_staging_before_snapshot). NOT classed. The first log shows NameError `suppressed_superseded_rows` and `keep_phones`; I did not trace either name. They may come from the scaffold's mechanical fill.
- Not run: test_cpa_fast_command_wire_agree, test_pre_agent_rung_tier, the 204-file wider run, the six unclassed reds of run 1, the kanban worker proof (item 3 of Left).

Seen while scaffolding, to check with the owner, not proved faults: lane 06's wip persistence/sqlite/_backend.py lacks the "fork" attribute that lane 08's wip has in the same file (both lanes list the file), and persistence/sqlite/_schema_ddl.py had none of the fork's session columns (effective_last_active and others) in the wip branches read at 00:50 PST.
Scaffold order: stage.sh, scaffold.sh 10, overlay.py, fill2.py theirs, fix.py, then the hand fixes listed in its README.
