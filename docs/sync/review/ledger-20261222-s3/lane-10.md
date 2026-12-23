# Slice 3, lane 10 (cli-core), card t_92fc7d7b

Base 3307790714c3, merged with 8868ca718caa. Conflict fingerprint cfc9b604f4d8 matched the brief. 19 files, 41 hunks: 18 resolved, 1 deleted. The commit is not buildable alone.

## Files

| File | Choice | Why | Residual risk |
|---|---|---|---|
| `hermes_cli/cli_commands_mixin.py` | both | fork `/browser` probes (R1), `/reasoning persistent`, `/boomerang`, route carry; upstream's `browser` package does the `browser_exec` cleanup | see the first OPERATOR-DECISION |
| `hermes_cli/main.py` | both | `gateway service-status` answers before the worker grant claim; upstream's subcommand registry; a doubled `_apply_process_env_files()` call removed | `_run_and_exit_oneshot` and its SIGTERM recorder are gone (moved functions) |
| `hermes_cli/cli_agent_setup_mixin.py` | both | in-process kanban worker, card pin refusal and persistent-trial refusal kept; upstream's `allow_fallback` added to the fallback condition; viewer callbacks only when not in process | the agent gets upstream's `persistence=` from the store stand-in; None if that has no `persistence` attribute |
| `hermes_cli/oneshot.py` | upstream, plus 2 fields | upstream keeps only the output contract; the fork's `served_model` and `service_tier_served` stay in the usage report | both can be null, see FOLLOWUP lane 09 |
| `cli.py` | both | fork `/undo`, `/redo`, `/branch`, `/model <effort>`, `/boomerang`, signaled-worker finalize; upstream's structure | none known |
| `hermes_cli/cli_chat_turn_mixin.py` | both | in-process worker turn and undo hook kept; the abandoned-turn code moved to `cli_abandoned_turn.py` | none known |
| `hermes_cli/cli_config_load.py` | upstream | config comes from `load_config()`; the fork-only keys are in the fork's DEFAULT_CONFIG | unset `delegation.max_iterations` in the classic CLI goes from 45 to 250, the fork's own cap (R3-2) |
| `hermes_cli/cli_info_mixin.py` | both | the fork's route-gated `/fast` availability replaces upstream's inner `route` helper | none known |
| `hermes_cli/cli_session_mixin.py` | both | route-known carry, unknown-token display, shell-safe titles | none known |
| `hermes_cli/cli_init_mixin.py` | both | fork startup model alias handling; upstream's session store warning | none known |
| `hermes_cli/cli_model_switch_mixin.py` | both | fork switch target format and canonical result | none known |
| `hermes_cli/cli_process_notifications.py` | both | upstream's module path, the fork's delivery completion with retry | needs `complete_event_delivery_with_retry` in `agent/subagents/background.py`; lane-06-wip has it |
| `hermes_cli/cli_single_query.py` | both | leftover steers are reported before the failed-turn worker exit | none known |
| `hermes_cli/main_tui_launch.py` | both | exit summary moved to `chat_launch.py`; the fork's removal of `_pin_kanban_board_env` stands (e34b8e77b69) | some tests still patch that name, see FOLLOWUP |
| `tests/hermes_cli/test_cli_force_redraw.py` | both | cases of both sides | none |
| `tests/hermes_cli/test_cli_init.py` | both | fork-added cases kept; unchanged base cases go as upstream decided | none |
| `tests/hermes_cli/test_cli_interrupt_ack_race.py` | both | cases of both sides | 1 red, see the test table |
| `tests/hermes_cli/test_cli_prefix_matching.py` | both | fork-added cases kept | none |
| `tests/hermes_cli/test_session_recap.py` | deleted | its module is gone (579eca45fa9); the fork had changed blank lines only | none |

Extra edits, in files no lane lists:

- `hermes_cli/chat_launch.py`: the resume hint quotes the title with `hint_value` (moved from `main_tui_launch.py`; lane 08's note on the card).
- `hermes_cli/cli_abandoned_turn.py`: `_carry_route_known` when the session id moves (moved from `cli_chat_turn_mixin.py`).
- `hermes_cli/subcommands/_registry.py`: the fork subcommands `worktree-cache` and `delegation-unit` (hidden).
- `tests/hermes_cli/test_cli_retired_model_rewrite.py`: repointed to `launch_gateway_chat`.
- `tests/gateway/test_cpa_fast_command_wire_agree.py`, `tests/gateway/test_pre_agent_rung_tier.py`, `tests/hermes_cli/test_oneshot_reasoning_and_tier.py`: only the cases that call the removed `oneshot._run_agent` are dropped.
- Deleted: `tests/hermes_cli/test_oneshot_chat_identity.py`, `tests/hermes_cli/test_oneshot_sigterm_blackbox.py`. They test only the removed in-process `-z` runner.

Take the first three from this branch. They do not exist at 3307790714c3.

## Moved functions

- `_run_agent`, `_LIVE_AGENT`, `live_agent` (oneshot.py) and `_run_and_exit_oneshot`, `_record_abandoned_oneshot_turns`, `_install_oneshot_abandon_on_signal` (main.py): dropped with 936f3465f82. The base already sent `-z` through `launch_gateway_chat`, so nothing reached them. Kanban workers run `chat -q` (kanban_db_dispatch.py), not this file (R3-6).
- `_cli_config_defaults` (cli_config_load.py): dropped with 97c097dedcc; its fork-only keys are in DEFAULT_CONFIG. The CJK tokenizer's environment carrier goes with the tokenizer (R3-4).
- `_bind_route_known` and `_raise_worker_exit`, imported by clean files, still exist.

## Registry features

- Row 17, `/undo` and `/redo`: kept in `cli.py`. tests/cli/test_undo_redo_half_turn.py, 8 passed.
- Row 18, `/branch`: kept in `cli.py`. NOT proved: tests/hermes_cli/test_branch_command.py errors in setup on `SessionStore._seed_chat_model_pins` (gateway session store, not this lane).
- Row 74, `/model <effort word>`: kept in `cli.py`. tests/fork_canaries/test_fork_canary_model_effort_typo.py, 66 passed.
- Row 79, kanban worker runs its turn in its own process: kept in `cli_agent_setup_mixin.py` and `main.py`. Session source 6 passed, lifecycle hooks 4, system interrupt 9, interrupt exit reason 2. In a throwaway copy of the chat identity test, with the two edits in its FOLLOWUP, `_init_agent` took the in-process path and passed 54 arguments; `init_agent` accepts every one. That used a fake agent, so no real model turn was run.

## Guards for the other fork behaviour

- Shell-safe titles: tests/hermes_cli/test_cli_hint.py, 8 title cases passed.
- Card pin refuses a different route: tests/hermes_cli/test_kanban_worker_route_runtime_pin.py, the refusal cases passed.
- Leftover steers: tests/hermes_cli/test_cli_leftover_steer_delivery.py, 7 passed.
- Subcommand `worktree-cache`: tests/hermes_cli/test_worktree_cache.py names it; `delegation-unit`: tests/hermes_cli/test_kanban_delegation_runner_board.py; `gateway service-status`: tests/hermes_cli/test_gateway_service_choice.py; `/boomerang`: tests/cli/test_boomerang_command.py. None of these four was run.
- NO-GUARD: `_carry_route_known` on a session id change (`cli_abandoned_turn.py`, `cli_session_mixin.py`, `cli_commands_mixin.py`). No test names it.
- NO-GUARD: `served_model` and `service_tier_served` in the `-z` usage report. No test names `service_tier_served`.
- NO-GUARD: CLI `/reasoning persistent`. No test names it or `persistent_reasoning`.
- NO-GUARD: the order "service-status before the worker grant claim". I found no test for the order itself.

## Follow-ups

- FOLLOWUP (lane 08): `tests/hermes_cli/test_cli_hint.py`, test_the_live_checkout_block_message_names_a_clonable_path: import _block_message from approval.detection.self_repo_guard (moved there from tools.self_repo_guard; lane 13 owns the module).
- FOLLOWUP (none): `hermes_cli/setup_quick.py`, line 290: `from toolsets import resolve_toolset` -> `from tools.toolsets import resolve_toolset`; root toolsets.py is only a forwarding stub now.
- FOLLOWUP (none): `agent/fork_ext/tool_gate.py`, line 102: `from toolsets import TOOLSETS` -> `from tools.toolsets import TOOLSETS`.
- FOLLOWUP (lane 09): `gateway/run_turn_runner.py`, _LEDGER_PASSTHROUGH_KEYS: add "served_model" and "service_tier_served", or `-z --usage-file` writes null for both. The base has the same gap, so this is not a merge regression.
- FOLLOWUP (lane 03): `hermes_cli/config_defaults.py`, DEFAULT_CONFIG: no edit; must keep browser.record_sessions, browser.camofox, code_execution.max_parallel_tool_calls (4), delegation.resume_on_restart (True), delegation.max_iterations (250): the classic CLI reads them from here now. lane-03-wip f4c7a03c341c has all five.
- FOLLOWUP (none): `tests/hermes_cli/test_kanban_worker_chat_identity.py`, _fake_cli and test_dispatcher_env_reaches_chat_q_agent_identity: stale on the base too: drop the monkeypatch of cli._prepare_deferred_agent_startup (gone) and add _ensure_gateway_session=noop to the fake CLI. With both edits the test passes on this lane's files.
- FOLLOWUP (none): `tests/hermes_cli/test_classic_cli_routing.py, test_argparse_flag_propagation.py, test_gateway_startup_consent.py, test_tui_first_run_routing.py, and upstream's test_cli_partial_update_hint.py, test_cli_startup_model_cost_guard.py, test_resume_latest_and_in_dir.py, if present in the assembled tree`, fixtures: drop the monkeypatch of main._pin_kanban_board_env: the fork deleted that function on purpose (e34b8e77b69, #2241). Upstream's test_pin_kanban_board_env.py must stay deleted.

Cross-lane check: I listed every first-party name this lane imports that upstream does not define, and looked it up on the newest branch of each lane that edits its module (about 02:10 PST). Every one that a lane had pushed is present. `agent/turn_finalizer.py` (lane 38) had no pushed version to read; `cli.py` and `cli_single_query.py` need `emit_abandoned_session_ends` there.

## Operator decisions

- OPERATOR-DECISION: `/reasoning persistent`. I kept the fork's session-only App Server trial, and it runs first. So upstream's `persistent_rejection` is not reached for that word, and the usage line may offer the word on a direct OpenAI route that the fork then refuses.

## Tests

Hermetic single-file runs in a scaffold tree: the staged merge with other lanes' wip branches laid over it and mechanical fills. A red here can come from the scaffold.

| Test file | Result | Class of each red |
|---|---|---|
| test_cli_prefix_matching | 15 passed (run 2) | |
| test_cli_force_redraw | 27 passed (run 2) | |
| test_cli_init | 51 passed, 1 skipped (run 2) | |
| test_cli_interrupt_ack_race | 5 passed, 1 failed | the red raises on `_append_multimodal_context(preflight_compressed=...)` inside agent/turn_context.py: mismatched halves in the scaffold. The second red of run 2 came from `suppressed_superseded_rows` in agent/session_persistence.py (lane 33 owns it) and passed once the scaffold defined it |
| test_cli_retired_model_rewrite | 12 passed | |
| test_oneshot_reasoning_and_tier | 6 passed | |
| test_cli_hint | 134 passed, 1 failed (run 2) | stale import, FOLLOWUP lane 08 |
| test_kanban_worker_exit_interrupt_reason | 2 passed | |
| test_kanban_worker_lifecycle_hooks | 4 passed | |
| test_kanban_worker_session_source | 6 passed | |
| test_kanban_worker_system_interrupt | 9 passed | |
| test_exit_summary_resume_hint | 24 passed | |
| test_cli_provider_resolution | 22 passed | |
| test_cli_fallback_chain_hot_reload | 2 passed | |
| test_model_switch_cold_init | 10 passed | |
| test_cli_leftover_steer_delivery | 7 passed | |
| tests/cli/test_undo_redo_half_turn | 8 passed | |
| fork_canaries/test_fork_canary_model_effort_typo | 66 passed | |
| test_kanban_worker_route_runtime_pin | 13 passed, 7 failed | the 7 reds need the `anthropic` package, missing in this venv; they are the cases where a fallback must succeed |
| test_kanban_worker_chat_identity | 11 passed, 1 failed | stale test: the patched name is not in the base either (read, not run on the base); FOLLOWUP |
| test_classic_cli_routing | 2 errors | same: patches `_pin_kanban_board_env`; FOLLOWUP |
| test_argparse_flag_propagation | 7 passed, 2 failed | same; FOLLOWUP |
| test_kanban_worker_self_register | 3 passed, 1 failed | NOT classed: `release_stale_claims` returned 0, expected 1. That function is in the kanban store, not in this lane |
| tests/cli/test_kanban_exit_receipt | 30 passed, 1 failed | NameError `completion_handoff` in `judge_goal` (hermes_cli/goals/manager.py), not in this lane |
| test_cli_interrupt_abandoned_turn | 3 failed | NameError `set_blackbox_turn`, used in agent/turn_facade.py (lane 28) |
| test_branch_command | 9 setup errors | see row 18 |
| tests/agent/test_kanban_turn_recovery | red | missing fixture `kanban_pins`, NameError `raw`, store stand-in without `append_messages_batch`: not in this lane |
| gateway/test_cpa_fast_command_wire_agree | not run | blocked: `TEST_PLACEMENT_ROOT_RECEIPT` missing from the scaffold's tests/conftest.py |
| gateway/test_pre_agent_rung_tier | not run | blocked: `ProviderProfile` in the scaffold lacks the fork's `codex_subscription_backend` |
| gateway/test_managed_worker_routing_kwargs | not run | blocked: `TEST_PLACEMENT_ROOT_RECEIPT` missing from the scaffold's tests/conftest.py |
| the rest of the 204 files that name a lane module | not run | operator ruling of 01:20 PST. Run 1 saw reds, not classed, in tests/agent: test_bedrock_ultrafast, test_compaction_inflight_restatement_display, test_in_place_preflight_rewind, test_openai_ultrafast, test_tool_executor_checkpoint_paths; and tests/cli/test_kanban_signal_blackbox_turn |

## Checks

Markers (all four tokens), compile, names against both sides, duplicates. No data files in this lane. Missing names: fork-side only those under Moved functions plus the dropped test cases; upstream-side only `_pin_kanban_board_env` and the inner `route` helper of `_fast_command_available`. ruff F821/F811: one F821, `e` in `cli_init_mixin.py:506`, a closure called inside its own except block; upstream has the same line.

```
cli.py markers 0 names 84 dup []
hermes_cli/chat_launch.py markers 0 names 5 dup []
hermes_cli/cli_abandoned_turn.py markers 0 names 8 dup []
hermes_cli/cli_agent_setup_mixin.py markers 0 names 38 dup []
hermes_cli/cli_chat_turn_mixin.py markers 0 names 35 dup []
hermes_cli/cli_commands_mixin.py markers 0 names 98 dup []
hermes_cli/cli_config_load.py markers 0 names 10 dup []
hermes_cli/cli_info_mixin.py markers 0 names 55 dup []
hermes_cli/cli_init_mixin.py markers 0 names 19 dup []
hermes_cli/cli_model_switch_mixin.py markers 0 names 44 dup []
hermes_cli/cli_process_notifications.py markers 0 names 5 dup []
hermes_cli/cli_session_mixin.py markers 0 names 49 dup []
hermes_cli/cli_single_query.py markers 0 names 30 dup []
hermes_cli/main.py markers 0 names 105 dup []
hermes_cli/main_tui_launch.py markers 0 names 25 dup []
hermes_cli/oneshot.py markers 0 names 6 dup []
hermes_cli/subcommands/_registry.py markers 0 names 74 dup []
tests/gateway/test_cpa_fast_command_wire_agree.py markers 0 names 7 dup []
tests/gateway/test_pre_agent_rung_tier.py markers 0 names 13 dup []
tests/hermes_cli/test_cli_force_redraw.py markers 0 names 38 dup []
tests/hermes_cli/test_cli_init.py markers 0 names 55 dup []
tests/hermes_cli/test_cli_interrupt_ack_race.py markers 0 names 27 dup []
tests/hermes_cli/test_cli_prefix_matching.py markers 0 names 9 dup []
tests/hermes_cli/test_cli_retired_model_rewrite.py markers 0 names 9 dup []
tests/hermes_cli/test_oneshot_reasoning_and_tier.py markers 0 names 3 dup []
```
