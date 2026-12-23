# Lane 20 (agent-loop), card t_872039d4

Base 387f58d33d, upstream 2bd378ed1b (v0.23.0), conflict fingerprint 24cfa78d matched (git 2.53.0).
26 files: 25 resolved, 1 kept deleted. 3 extra_edits. The optional lint-normalising recipe was not used.

## Checks run

- No conflict markers in the 28 files; all parse with Python 3.14.
- ruff `F` rules: no finding that is absent from both parents (59 merged, 61 fork, 42 upstream).
- Function names compared with both parents; missing names are listed below.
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

## Registry features

All by reading the merged code against the fork's; no canary test was run.

- 3, 26, 27 (pins, model and effort announcements): `_emit_fallback_announce` and its callers kept.
- 28 (Claude CLI usage caps): scratch script gives `rate_limit` with fallback, same as the fork.
- 32, 34 (no-first-byte wall budget): monitor cut, evidence fields and disarm calls kept.
- 33 (deploy-drain credit): the `turn_recovery.py` lines are identical to the fork's.
- 40 (refusal floor detail) and 49 (one cause per failover): every fork line naming `stop_details`, `fallback_cause` and `fallback_events` is still there (same counts).
- 53 (evicted agent closes its context engine): kept in `release_clients` and `close`.
- 66 (implausible prompt reading): kept in `turn_usage.py`.
- 75 (tool-argument key order): `keep_tool_arg_order` read in `agent_init.py` and applied in `conversation_loop.py`.

## Follow-ups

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
