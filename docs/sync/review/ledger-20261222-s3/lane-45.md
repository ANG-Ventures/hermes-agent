# Lane 45 (tools-schemas), card t_c30b733f

17 files / 51 hunks resolved, 43 extra edits (6 new homes from the lane table, 2 product files and 35 test files). Staged-merge fingerprint cfc9b604... matched the brief. The commit is not buildable alone.

Five of the 17 are stubs now: the fork's changes to them are in the six new homes.

## Resolved files

| File | Choice and why | Residual risk |
|---|---|---|
| toolsets.py | upstream's stub, byte for byte; fork deltas in tools/toolsets.py | none known |
| model_tools.py | upstream's stub, byte for byte; fork deltas in tools/schemas.py and tools/calls.py | an old import fails under pytest, see FOLLOWUP |
| tools/tool_result_storage.py | upstream's stub, byte for byte; fork deltas in tools/results.py | none known |
| tools/tool_search.py | upstream's stub, byte for byte; fork delta in tools/deferral.py | none known |
| tools/thread_context.py | upstream's stub, byte for byte; fork delta in tools/context.py | none known |
| tools/registry.py | upstream, with its fixed `_TOOL_MODULES` list plus 5 fork modules (browser_tool, mem0_remember_tool, mixture_of_agents_tool, session_model_tool, skill_search). Fork put back: undeclared-argument log line and strict refusal, long-wait reporter, build-stage clock | a new fork tool module must be added to the list by hand or it is silently absent. The fork's `extra_accepted_args` is gone: upstream's `compat_args` replaces it |
| agent/tool_dispatch_helpers.py | union. Fork put back: card and vault mask, route-note relabel, trust name for bridge and execute_code rows, prior-turn image projection. Upstream's `untrusted_source` wins over the name | none known |
| tools/code_execution_rpc.py | upstream's request handling split into the fork's steps, plus the fork's parallel wire | none known |
| tools/code_execution_tool.py | upstream, plus the fork's parallel calls, blocked-call exception, agent_tools alias, session identity, untrusted marker, spill redaction with lookahead | the tool description text is the fork's: the prompt-surface fixture must be regenerated |
| tools/code_kernel.py | upstream's `_sanitize_cell_spill` replaces the fork's `_redact_cell_spill`; fork's parallel pool, per-cell authority under a lock, session env, untrusted marking kept | none known |
| tools/code_kernel_remote.py | upstream, plus session env per cell, untrusted marking, agent_tools alias | no test here ran a real remote backend |
| hermes_cli/tools_config.py | upstream's rows; the picker again offers the agent-browser install and Camofox (R1); moa key requirement kept | upstream's config migration treats Camofox as a catalog plugin; lane 03 owns that file |
| hermes_cli/subcommands/tools.py | upstream's help text plus the agent_browser and camofox keys | none known |
| tests/fixtures/resolution_allowlist.json | union of both lists | rows for files other lanes move may go stale |
| tests/tools/conftest.py | upstream plus the fork's leaked-process check and the block on a real agent-browser | none known |
| tests/tools/test_code_execution.py | union; one spill assertion follows the double redaction | none known |
| tests/tools/test_code_kernel.py | union | none known |

## New homes (extra edits from the lane table)

- tools/toolsets.py: 20 fork core tools, toolsets file_read, skills_read, messaging, moa, session_model, skill_search in skills, picker rows, default-off set. Upstream's `browser_vault` is out (R1).
- tools/schemas.py: vault note for the fork's vault tools, browser_type and browser_navigate rewriters, build-stage clock.
- tools/calls.py: capability-gap hook on every scope block; route-note relabel around handle_function_call.
- tools/deferral.py: capability-gap hook on tool_describe.
- tools/results.py: the two fork helpers for a remote worker with no environment yet. NEW EDIT, see next section.
- tools/context.py: log session tag carried to worker threads.

Product files no lane owns: agent/fork_ext/tool_gate.py, tools/capability_gap_hooks.py: imports repointed. 

44 files, hermes_cli/setup_quick.py among them, needed the same repointing and lane 33 or lane 50 already pushed the identical edit. They are NOT in this commit; the assembler gets them from those two manifests.

## A fault the tests found in the merge, fixed here

Upstream now saves an oversized JSON result as metadata, text, metadata. The fork's `untrusted_tools` marker of execute_code moved to the end, so web content printed by a large cell reached the model without its untrusted wrapper. tools/results.py::_pageable_tool_json now keeps the marker first. Guard: tests/tools/test_code_kernel.py::TestUntrustedStubOutput::test_oversized_web_cell_stays_delimited_after_result_persistence (red before, green after).

## Moved functions (14 rows, all answered)

- To tools/toolsets.py: CONFIGURABLE_TOOLSETS, _DEFAULT_OFF_TOOLSETS, _HERMES_CORE_TOOLS, TOOLSETS carried; _LEGACY_TOOLSET_MAP carried (moa_tools, browser_tools).
- To tools/schemas.py: _rewrite_browser_vault, _rewrite_input_tool_for_vault, _DYNAMIC_SCHEMA_REWRITERS, _compute_tool_definitions carried.
- To tools/calls.py: _dispatch_bridge_tool, handle_function_call carried.
- To tools/results.py: maybe_persist_tool_result carried, with _host_spill_unreachable_reason and _inline_head_tail.
- To tools/deferral.py: dispatch_tool_describe. To tools/context.py: propagate_context_to_thread.

## Registry features and fork tool names

Row 7 (messaging + moa toolsets present): both are in tools/toolsets.py::TOOLSETS. Test: tests/agent/test_fork_custom_toolsets.py, 6 passed.

Run-time proof, with every other lane's pushed branch laid over mine: `registry.get_entry()` finds every name of `_HERMES_CORE_TOOLS` and of all toolsets except `send_message`, which is deliberately not a model tool (slice 1 ruling 13). So these fork names are registered: browser_back, browser_click, browser_console, browser_get_images, browser_lease_release, browser_navigate, browser_press, browser_scroll, browser_snapshot, browser_type, browser_vision, browser_vault_enter_code, browser_vault_fill, browser_vault_list, browser_vault_save_login, browser_vault_unlock, kanban_attachment_read, mem0_remember, session_model, skill_search, mixture_of_agents.

## Fork behaviour and its guard

- Fork toolsets and core tools: test_fork_custom_toolsets.py, test_readonly_toolsets.py, test_builtin_browser_offered_by_default.py, test_browser_vault.py.
- mem0_remember in reviews: test_background_review_mem0_remember.py. Log session tag: test_background_review_session_tag.py.
- Undeclared arguments: test_registry_unknown_args.py.
- Large result with no readable place: test_tool_result_storage_remote_reader.py.
- Spill redaction: test_code_execution_spill_redact.py. Parallel calls: test_code_kernel_parallel_rpc.py.
- Card mask: test_redact_cards.py. Untrusted marking: test_code_kernel.py. Capability-gap hooks: test_capability_gap.py.
- Picker rows: test_tools_config.py is green, but I did not check that it fails without them.

I removed only the marker fix to see its test go red. For the other lines the guard is named by what it asserts, not by a red run.

NO-GUARD: the long-wait reporter around registry.dispatch (tools/tool_wait_watchdog.py): I did not find or run a test for the call site.
NO-GUARD: the build-stage clock lines in tools/registry.py and tools/schemas.py: same.
NO-GUARD: session identity sent to a remote kernel cell: no remote backend was run.

OPERATOR-DECISION: none open. Decided by the rulings: agent-browser and Camofox stay in the picker (R1); the Yuanbao row is out of the picker (R3-4).

## Follow-ups in other lanes' files

- FOLLOWUP: tools/terminal_tool.py (lane 37), `_executor_safe_foreground_timeout` line 146: `from terminal_backends.process_registry import _EXECUTOR_DEADLINE_MARGIN_S` becomes `from terminal_backends.process_registry_wait import _EXECUTOR_DEADLINE_MARGIN_S` (lane 27 put it there). RUNTIME BREAK: until then every foreground terminal command in a gateway returns an ImportError text. Proved both ways in my overlay: test_gateway_foreground_deafness.py 9 red then 48 green, test_terminal_promoted_note_wait.py 7 red then 8 green, test_delegate_pool_placement.py 1 red then 16 green.
- FOLLOWUP: tests/tools/test_fork_bridge_seed_refused.py (lane 49), `_run`: patch `agent.turn_interrupt_exit.interruptible_backoff_sleep` (and `agent.turn_api_error.interruptible_backoff_sleep` as it does), not `agent.turn_recovery.interruptible_backoff_sleep`, which is gone. Proved: tests/tools/test_refused_fork_stop_scope.py 3 red then 4 green.
- FOLLOWUP: tui_gateway/session_workdir.py (lane 43), `_persist_submit_user_row` line 828 and the six other uses: `_persistence_for` (tui_gateway/store_handles.py) is not bound in the module in the overlay with the lane 43 wip: NameError on the submit-time user row. Tests: tests/agent/test_redact_cards.py::test_submit_time_user_row_is_masked_when_switched_on, ::test_submit_row_adoption_does_not_rewrite_the_card_back.
- FOLLOWUP: gateway/platforms/base.py (lane 42), `_fire_post_delivery_callback` line 4386: `int(generation)` gets an asyncio.Event and raises TypeError. Test: tests/tools/test_session_model_tool.py::test_boundary_runs_the_real_reasoning_handler. Seen with the lane 42 wip.
- FOLLOWUP: OLD NAMES, tests only (an import of a moved root module fails under pytest). Rule: `model_tools.get_tool_definitions`, `.check_toolset_requirements`, `.get_toolset_for_tool`, `._clear_tool_defs_cache` -> `tools.schemas.*`; `model_tools.handle_function_call`, `._dispatch_bridge_tool` -> `tools.calls.*`; `model_tools._run_async` -> `tools.context.run_async`; a bare `import model_tools` that only loads the tools -> `import tools.schemas`. Files: lane 49: tests/agent/test_model_slot_alias_contract.py, tests/agent/test_route_note_ingest.py, tests/golden/tool_gate/runner.py, tests/integration/test_boomerang_auto_routing.py, tests/integration/test_boomerang_parent_routing_http.py, tests/tools/test_boomerang_fork_openai_seat.py, tests/tools/test_boomerang_fork_permissions.py, tests/tools/test_delegate.py, tests/tools/test_delegate_sign_grant.py, tests/tools/test_delegate_tool_fork_mode.py, tests/tools/test_delegate_tool_fork_pin.py, tests/tools/test_fork_bridge_lanes.py, tests/tools/test_fork_bridge_seed_refused.py, tests/tools/test_fork_direct_api_lanes.py, tests/tools/test_fork_turn_prefix.py, tests/tools/test_subagent_send_origin.py. Lane 48: tests/run_agent/test_run_agent_tool_exec.py. Lane 26: tests/hermes_cli/test_kanban_worker_spawn_toolsets.py. Lane 23: tests/agent/test_redact_served_replies_logs.py. Lane 29: tests/agent/test_credential_pool_interrupt.py. Lane 38: tests/agent/test_kanban_stop.py. Lane 37: tests/tools/test_browser_lease.py. Lane 42: tests/tools/test_send_message_origin.py. No lane in the table, edited by another lane's branch: tests/agent/test_anthropic_credential_ownership.py, tests/agent/test_aux_runtime_follows_credential_swap.py, tests/agent/test_shell_hooks_fail_closed.py, tests/gateway/test_pre_agent_rung_tier.py, tests/tools/test_rail_preflight.py.
- FOLLOWUP: ASSEMBLER, same file in two manifests: for these 13 extra edits take lane 45's copy LAST. Each is a three-way merge of my edit with the other lane's copy, so nothing of theirs is lost: agent/fork_ext/tool_gate.py (lanes 50); tests/agent/test_malformed_tool_args_not_truncation.py (lanes 33); tests/agent/test_readonly_toolsets.py (lanes 50); tests/agent/test_redact_cards.py (lanes 33, 41); tests/agent/test_resume_interlock.py (lanes 33); tests/gateway/test_fallback_tier_bounded_overlay.py (lanes 14, 33); tests/gateway/test_fallback_tier_cached_reuse.py (lanes 14, 33); tests/gateway/test_fast_off_command_during_fallback.py (lanes 14, 33); tests/gateway/test_route_change_turn_contract.py (lanes 14, 33); tests/hermes_cli/test_capability_gap.py (lanes 50); tests/hermes_cli/test_kanban_browser_capability_split.py (lanes 50); tests/run_agent/test_rate_limit_long_reset_failover.py (lanes 14, 33); tests/tools/test_code_kernel_parallel_rpc.py (lanes 50).
- FOLLOWUP: docs/sync/fork-features.json row 7 (messaging + moa toolsets): the file path `toolsets.py` becomes `tools/toolsets.py`.

## Checks

- Conflict markers (all four tokens) in the 60 files: 0. Python compiles. The JSON file parses.
- Names against both sides, 22 Python files of the lane table: no upstream name missing, no duplicated function or test name. Fork-added names gone: `_redact_cell_spill` and `_RUNNER_SPILL_BYTES`, both replaced by upstream's `_sanitize_cell_spill` and `_RUNNER_SPILL_CHARS`. The other names that differ from the fork were removed or moved by upstream.
- The 5 stubs are byte-identical to upstream (cmp).

## Tests

Run on msa2-4 through the test gate, one file at a time, sandboxed HOME, HERMES_HOME unset. The tree was the brief's scaffold with the other lanes' pushed branches (final or wip) laid over it, so a red can come from a wip file. The results below are the last run of each file.

| Test file | Result | Red class |
|---|---|---|
| tests/agent/test_auxiliary_client.py | 1 failed, 217 passed | the same 1 is red on the base |
| tests/agent/test_background_review_mem0_remember.py | 12 passed |  |
| tests/agent/test_background_review_session_tag.py | 2 passed |  |
| tests/agent/test_fork_custom_toolsets.py | 6 passed |  |
| tests/agent/test_loop_cap_denial.py | 5 passed |  |
| tests/agent/test_malformed_tool_args_not_truncation.py | 4 passed |  |
| tests/agent/test_model_slot_seats.py | 27 passed |  |
| tests/agent/test_readonly_toolsets.py | 5 passed |  |
| tests/agent/test_redact_cards.py | 3 failed, 108 passed, 2 skipped | 1 red on the base too (native vision meta); 2 BLOCKED-BY lane 43 (`_persistence_for`) |
| tests/agent/test_resume_interlock.py | 4 passed |  |
| tests/agent/test_route_note_ingest.py | 33 failed, 34 passed | not mine to edit (lane 49). Errors read: build_api_messages(moa_config), steer_user_row(agent), 2 x `model_tools.registry` (old name). The rest not classified |
| tests/agent/test_tool_dispatch_helpers.py | 32 passed |  |
| tests/gateway/test_fallback_tier_bounded_overlay.py | 7 passed |  |
| tests/gateway/test_fallback_tier_cached_reuse.py | 4 passed |  |
| tests/gateway/test_fast_off_command_during_fallback.py | 5 failed | not classified: the stub lacks interim_assistant_messages_enabled, read by gateway/session_execution.py:280 |
| tests/gateway/test_route_change_turn_contract.py | 76 failed, 4 passed | constructor keyword repointed to lane 41's `_live_status_adapter`; the rest (`assert 0 == 1`, MagicMock > int) not classified, gateway lanes |
| tests/hermes_cli/test_capability_gap.py | 6 failed, 32 passed | the same 6 are red on the base 3307790714c3 on this host |
| tests/hermes_cli/test_cli_async_delegation_delivery.py | 5 passed |  |
| tests/hermes_cli/test_kanban_browser_capability_split.py | 23 passed |  |
| tests/hermes_cli/test_kanban_placement_failfast.py | 104 passed |  |
| tests/hermes_cli/test_kanban_set_model_live.py | 21 passed |  |
| tests/hermes_cli/test_tools_config.py | 49 passed, 6 skipped |  |
| tests/run_agent/test_rate_limit_long_reset_failover.py | 1 failed, 24 passed | green on the base. No wait recorded where the test expects 30 s; the sleep moved to agent/turn_interrupt_exit.py and I think the patch target is stale. Not proved |
| tests/run_agent/test_run_agent_api_kwargs.py | 85 passed |  |
| tests/run_agent/test_run_agent_conversation.py | 2 failed, 86 passed | 1: patches agent.turn_overflow.time, gone there; 1: api hooks fire 0 of 2, not classified. Turn-loop lanes; not run on the base |
| tests/tools/test_browser_vault.py | 96 passed, 2 skipped |  |
| tests/tools/test_builtin_browser_offered_by_default.py | 3 passed |  |
| tests/tools/test_code_execution.py | 45 passed |  |
| tests/tools/test_code_execution_spill_redact.py | 13 passed |  |
| tests/tools/test_code_kernel.py | 52 passed |  |
| tests/tools/test_code_kernel_parallel_rpc.py | 14 passed |  |
| tests/tools/test_delegate_pool_placement.py | 16 passed | green with the terminal_tool.py FOLLOWUP applied; 1 red without |
| tests/tools/test_foreground_interrupt_rc130.py | 3 passed |  |
| tests/tools/test_gateway_foreground_deafness.py | 48 passed | green with the terminal_tool.py FOLLOWUP applied; 9 red without |
| tests/tools/test_kanban_attach_fail_closed.py | 17 passed |  |
| tests/tools/test_kanban_attachment_read.py | 11 passed |  |
| tests/tools/test_kanban_show_bounded.py | 3 passed |  |
| tests/tools/test_model_tools.py | 49 passed |  |
| tests/tools/test_refused_fork_stop_scope.py | 4 passed | green with the lane 49 test FOLLOWUP applied; 3 red without |
| tests/tools/test_registry.py | 35 passed |  |
| tests/tools/test_registry_unknown_args.py | 6 passed |  |
| tests/tools/test_session_model_tool.py | 2 failed, 61 passed | lane 50's copy. BLOCKED-BY lane 42 (generation) and 1 not classified: preview sees provider claude-apr, typed /model sees nous (lane 05 area) |
| tests/tools/test_skill_search.py | 78 passed |  |
| tests/tools/test_terminal_promoted_note_wait.py | 8 passed | green with the terminal_tool.py FOLLOWUP applied; 7 red without |
| tests/tools/test_tool_result_storage.py | 65 passed |  |
| tests/tools/test_tool_result_storage_remote_reader.py | 3 passed |  |
| tests/tools/test_tool_search.py | 61 passed |  |
| tests/tools/test_turn_user_anchor_identity.py | 19 failed, 1 passed | 15 x SessionDB refuses a path that is not state.db; 4 x agent stub lacks _current_turn_message_uid. Store and turn-context lanes |
| tests/tui_gateway/test_gui_surface_toolsets.py | 17 passed |  |
| tests/tui_gateway/test_tui_gateway_server_browser_manage.py | 21 passed |  |

Not run: none of the extra edits.
