# Lane 20 (agent-loop), card t_872039d4

Base 387f58d33d, upstream 2bd378ed1b (v0.23.0), conflict fingerprint 24cfa78d matched (git 2.53.0).
26 files: 25 resolved, 1 kept deleted. 3 extra_edits. The optional lint-normalising recipe was not used.

## Per file

Both sides were combined in every file: upstream's structure with the fork behavior put back. The line gives what to look at and the residual risk.

- agent/activity_tracking.py: activity persistence merged; low risk.
- agent/chat_completion_stream_monitor.py: upstream's abandon logic plus the fork's wall-budget poll; new upstream limit of 3 kills per attempt; medium risk (threads).
- agent/empty_response_guard.py, agent/stream_diag.py, agent/turn_loop_errors.py: text-level conflicts; low risk.
- agent/error_surface.py, agent/stream_delivery.py: small merges; low risk.
- agent/turn_response_intake.py: upstream relays reasoning on tool-only turns; low risk.
- agent/error_classifier.py: fork relay verdicts kept, upstream plan-limit and data-policy verdicts added; see OPERATOR-DECISION.
- agent/turn_final_response.py: held-stream finals added; medium risk, not importable yet.
- run_agent.py: upstream also releases memory providers and prepared compaction on eviction; the fork's context-engine shutdown stays; low risk.
- agent/client_lifecycle.py: Copilot refresh replaced by the provider-profile refresh, with the fork's credential pin; low risk.
- agent/interrupt_control.py: steer tickets plus the fork's drain-and-close; medium risk (locking), covered by the scratch script.
- agent/turn_api_request.py: fork wall-budget arming kept; low risk.
- agent/conversation_loop.py: prompt refresh epochs, held stream, early exits from upstream; fork wrappers kept; medium risk.
- agent/tool_executor.py: upstream data-use collection wraps the fork's activity heartbeat; medium risk.
- agent/turn_failure_copy.py: copy strings merged; low risk.
- agent/turn_recovery.py: fork relay waits kept, plan limits never switch models; medium risk.
- agent/turn_usage.py: fork anchor rules kept; medium risk.
- agent/turn_finalizer.py: veto path, memory mirror and prepare-ahead from upstream; fork tail steps kept; medium risk.
- agent/agent_init.py: moved blocks taken from upstream's new modules; medium risk.
- agent/agent_runtime_helpers.py: auth recovery now delegates to upstream's module; HIGH until the credential_auth_recovery FOLLOWUP is applied.
- agent/chat_completion_helpers.py: largest merge (streaming); medium risk.
- tests/agent/test_stream_serving_provider.py: import stays on `tests.run_agent._run_agent_helpers`. Not run: it needs `run_agent`.
- tests/agent/test_turn_retry_state.py: upstream's version. Not run: it needs `conversation_loop`.

## Checks run

- No conflict markers in the 28 files; all parse with Python 3.14.
- ruff `F` rules: no finding that is absent from both parents (59 merged, 61 fork, 42 upstream).
- Function names compared with both parents; missing names are listed below.
- No duplicated function, method or test name inside a file (property getter/setter pairs only).
- Fork helpers in these files that lost their last caller: one, `_recovered_after_swap`; see the first FOLLOWUP.
- Static import and call-signature check of the 28 files against the staged tree. What is left is in the FOLLOWUP lines.
- Scratch script (not a test suite), with the conflicted files of other lanes taken from the fork side and two modules stubbed (`agent.route_note_ingest`, `hermes_cli.anon_auth`): steer drain/close/withdraw with tickets passed; the error classifier was compared with the fork's on 10 errors and differs on two, both upstream behavior: a Nous usage-window 402 and `data_policy_denied` no longer fall back to another model.
- NOT run: any pytest. `run_agent`, `agent_init`, `conversation_loop`, `chat_completion_helpers`, `agent_runtime_helpers`, `tool_executor`, `turn_recovery`, `turn_finalizer` and `turn_final_response` cannot be imported until the other lanes land, so they are checked statically only.

## Deleted

- `tests/agent/test_run_agent.py`: the fork split it into `tests/run_agent/`. Upstream's +7/-67 adds no case: it removes three Copilot tests and the rest is lint. See the FOLLOWUP lines for the split files.

## Fork code carried into upstream's new files (extra_edits)

- `agent_init_memory_provider.py`: the fork's warning marker in the unavailable-provider text.
- `agent_init_compression_notice.py`: the opt-out text names `compression.per_model_builtins false`.
- `primary_runtime_snapshot.py`: `model_slot` of the captured route (t_5c87d313).

## Names gone from these files

- Moved by upstream: `_warn_memory_provider_unavailable`, `_unavailable_warning_key`, the autoraise notice helpers, `_snapshot_primary_runtime`, `_build_primary_runtime_snapshot`, `_managed_local_load_notice`, `_ToolCallAccumulator`, `_is_codex_token_expired`, `reset_codex_reasoning_replay`, `_recover_stale_codex_reasoning`.
- Copilot code removed by upstream (2e30ce41c9): the `_is_copilot_*` checks, `_apply_copilot_token`, both Copilot refresh methods, `_is_stale_copilot_credential_error`, `_ensure_copilot_headers`. The fork's change there was the credential pin (t_c503c92a) and `@route_mutation`; both are now on `_try_refresh_provider_runtime_credentials`.
- Also gone with upstream: `_configure_ollama_num_ctx`, `_clamp_compressor_to_ollama_num_ctx`, `_emit_compression_summary`.
- `_buffer_fallback_notice` (upstream) stays out: the fork had already replaced it with `_emit_fallback_announce`.
- `tests/agent/test_turn_retry_state.py`: `EXPECTED_FIELDS` had no reader and is dropped. The Copilot alias test is replaced by `test_refresh_provider_check_accepts_alias_spellings`.

## Behavior choices

- Interrupt close: callers pass the fork's `interrupted_assistant_tail` and upstream's `stopped`. `_return_interrupted` in `conversation_loop.py` now passes `stopped=True` too.
- Steer at turn end: the fork's drain-and-close under one lock, with upstream's tickets. A ticketed steer stays buffered for its claim.
- Stream kill: upstream's `_rearm_or_abandon_after_kill`; its reconnect line keeps the fork's text. Empty chunks still do not reset the delegate hung-child clock (#1617).
- The bridge `safeguard_refusal` re-raise (t_997efe88) also covers the error of an abandoned stream.
- A plan-limit 402 (`usage_window`) never switches models, and the fork's long-reset failover now skips it too.

## Clean-merged files that received moved code

- The three extra_edits were read whole after the edits: the fork's changes to the moved functions are in them.
- agent/credential_auth_recovery.py: read. It LOSES a fork guard; see the first FOLLOWUP.
- agent/credential_pool_model_cooldowns.py, `pool_failure_reason`: read. It keeps the fork's unverified-billing case.
- agent/turn_recovery_codex.py, agent/chat_completion_local.py, agent/chat_completion_helpers_tool_calls.py: the fork had not changed the moved functions (compared with the base). Not read line by line.

## Defaults (R6)

`compression.prepare_ahead` is new and off. The auth refresh cap is still 2. No config default owned by these files changed. The fallback behavior below did change.

## Registry features

Checked by reading the merged code against the fork's; no canary test was run.

- 3, 26, 27 (pins, model and effort announcements): `_emit_fallback_announce`, agent/chat_completion_helpers.py:3004; `recovery_should_announce`, agent/agent_runtime_helpers.py:1471.
- 28 (Claude CLI usage caps): agent/error_classifier.py:288-293; the scratch script gives `rate_limit` with fallback, same as the fork.
- 32 (no-first-byte wall budget): armed at agent/turn_api_request.py:198, polled at agent/chat_completion_stream_monitor.py:147, cut at agent/chat_completion_helpers.py:6398, classified at agent/error_classifier.py:1206.
- 33 (deploy-drain credit): agent/turn_recovery.py:2217 and 2263, identical to the fork.
- 34 (cut evidence): agent/chat_completion_helpers.py:6398-6411.
- 40 (refusal floor detail): agent/chat_completion_helpers.py:5881-5988.
- 49 (one cause per failover): agent/chat_completion_helpers.py:639 and 3228.
- 53 (evicted agent closes its context engine): run_agent.py:1063 and 1098.
- 66 (implausible prompt reading): agent/turn_usage.py:199-210.
- 75 (tool-argument key order): agent/agent_init.py:691, agent/conversation_loop.py:1186-1200.

## Operator decisions

OPERATOR-DECISION: a Nous usage-window 402 no longer falls back to another model. The fork fell back; upstream ends the turn with a limit card. I took upstream's. To keep the fork's, drop the `usage_window` guard in `turn_recovery.py` and the classifier verdict.
OPERATOR-DECISION: a `data_policy_denied` error no longer falls back to another model. The fork classified it as `format_error` and fell back; upstream ends the turn. I took upstream's.

## Follow-ups

FOLLOWUP: agent/credential_auth_recovery.py needs both `agent._swap_credential(...) is False` checks replaced with `not _swap_installed(agent, ...)`, imported from `agent.agent_runtime_helpers` inside the function. No lane owns this file, so the assembler must do it. The fork returned through `_recovered_after_swap`; without it a refresh that installs no usable key counts as recovered and the turn retries without a credential.
FOLLOWUP: agent/message_sanitization.py needs `close_interrupted_tool_sequence` to accept BOTH `interrupted_assistant_tail` and `stopped` and keep both behaviors (lane 23). Taking one side raises TypeError on every interrupted turn.
FOLLOWUP: agent/prompt_builder.py needs to keep the fork's `steer_user_row(steer_text, *, agent)` (lane 23). `agent_runtime_helpers.py` passes `agent=`.
FOLLOWUP: tools/delegate_tool.py needs the `child.steer` wrapper (line 361 in the staged tree) to accept and forward `ticket=None` (lane 15). `gateway/session_queued_controls.py` can pass a ticket.
FOLLOWUP: tests/run_agent/test_run_agent_api_kwargs.py needs `test_reasoning_sent_for_copilot_gpt5` removed (upstream removed it with Copilot).
FOLLOWUP: tests/run_agent/test_run_agent_misc.py needs `test_aiagent_uses_copilot_acp_client` removed (same reason).
FOLLOWUP: tests/run_agent/test_run_agent_init_memory.py needs to import `sanitize_context` from `agent.memory_context`.
FOLLOWUP: tests/agent/test_memory_provider_unavailable_warning.py needs to use `agent.agent_init_memory_provider` instead of `agent.agent_init`.
FOLLOWUP: tests/agent/test_codex_context_policy.py needs to import `_build_codex_gpt5_autoraise_notice` from `agent.agent_init_compression_notice`.
FOLLOWUP: tests/agent/test_invalid_context_length_warning.py needs its `agent.agent_init.query_ollama_num_ctx` patch removed.
FOLLOWUP: tests/agent/test_session_affinity_header.py needs its `agent.agent_init.query_ollama_num_ctx` patch removed.
FOLLOWUP: tests/agent/test_usage_pricing.py needs its `agent.agent_init.query_ollama_num_ctx` patch removed (lane 17).
