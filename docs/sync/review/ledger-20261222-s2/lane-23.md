# Lane 23 (agent-context), parity slice 2, card t_17c01234

Base 387f58d33da3, theirs 2bd378ed1b8d (v0.23.0), merge-base 818c13be1dc4. Conflict fingerprint reproduced: 24cfa78d683c (git 2.53.0).
22 files resolved, 3 extra_edits. This branch is not buildable alone.

Lint normalising (R4) was used as the merge aid on all 21 UU files, by the brief's recipe (ruff 0.15.22, upstream's ruff.toml, safe fixes).
`agent/memory_caller_scope.py` (AA) was done by hand from both copies.

## Files

- agent/context_engine.py: no hunk left after normalising. Both sides kept.
- agent/system_prompt.py: no hunk left after normalising. Both sides kept.
- agent/usage_anchor.py: no hunk left after normalising. The result equals the fork's normalised copy.
- agent/compression_facade.py: union. `_compress_context` takes the fork's `trigger_reason` and upstream's `overflow_reason`, and passes both on.
- agent/turn_overflow.py: union. The overflow call passes `trigger_reason` and `overflow_reason`.
- agent/turn_context_compaction.py: union. Every call passes upstream's `trigger` (telemetry) and the fork's `trigger_reason` (announce, log, blackbox row).
- agent/turn_preflight.py: upstream's order (feasibility check before the cooldown read) with the fork's `trigger_reason`.
- agent/conversation_compression_manual.py: union. The fork's identity signal on lock-skip and no-op paths stays.
- agent/conversation_compression_telemetry.py: upstream's attempt seed and `include_last_telemetry`, plus the fork's `remediation` and `attempt_metadata`.
- agent/context_compressor.py: union. Fork refusal handling and upstream's aux-route note both stay. Eleven functions moved to upstream siblings; the fork had not changed any of them.
- agent/conversation_compression.py: upstream's structure (attempt object, shared pre-commit deadline, `compression_deadline_scope`). Put back: aux cost sink, cancel event, `store_unavailable` failure class, `trigger_reason`. Two fork-changed functions went to their new files, see extra edits.
- agent/redact.py: union. One behaviour fix was needed, see "Fault found by running". Residual risk: `;`-delimited connection strings are now masked only by upstream's rule.
- agent/message_sanitization.py: fork close-row logic (hidden row, `_interrupt_close`, transcript-owning providers) plus upstream's `stopped` mark and reasoning-route table. `stale_thinking_reaches_wire` keeps the fork's must-echo answer when no api_mode is known, and otherwise asks upstream's `reasoning_replay_route`.
- agent/memory_caller_scope.py: upstream's file (both halves). The fork's `claim_instance` replaces upstream's: it also refuses a shared instance when multiplexing is off, and tracks no-weakref providers through their managers (`_no_weakref_claims`; upstream d0154fe03b and c9de60702c, neither in v0.23.0).
- agent/memory_manager.py: upstream's stuck-call gates, owner checks and moved helpers. Put back: turn handles, scrub-then-strip order, harness-metadata strip, idle worker retirement, tool re-index after initialize, card mask, `turn_user_at`, phone numbers unmasked (ruling 6). A refused hook call to `on_turn_start` returns `{}`. A refused provider is logged and also told to the user through `say`.
- agent/prompt_builder.py: upstream's index (no category descriptions, one-skill category on one row, file versions in the cache key). Put back: stale-module bridge, parse cache on disk, `promoted_skills`, the `*` compact index, kanban guidance, placement hint. Upstream moved the messaging-platform hints to their plugins; the fork had changed none.
- agent/shell_hooks.py: upstream's consent and sync functions. Put back: missing-hook policy, batching, fail-closed on callback error, secret-free names. The safe-worker check sits inside the fork's try block.
- agent/turn_context.py: upstream's `pre_llm_call` veto, run before compaction, plus the fork's early memory start. A vetoed prompt must not leave the host, so while a `pre_llm_call` hook is registered the memory start waits for the hooks. Residual risk: with such a hook the mem0 current-turn search overlaps compaction only, not prompt assembly. That mode ships switched off (`prefetch_on_current_turn`).
- hermes_cli/prompt_size.py: upstream's parser. It accepts any indent, so it covers the two forms `_SKILL_LINE_PREFIXES` listed.
- tests/agent/test_compression_review.py: union.
- tests/agent/test_compression_stall_deterministic_fallback.py: upstream's version plus the fork's pre-warm import. Upstream's `_wait_cancelled_workers_settled` replaces the fork's `_wait_for_detached_workers` (same check, same two call sites).
- tests/agent/test_memory_provider.py: union. Two cases now set `prefetch_spill_enabled: false` explicitly, so they hold under either shipped default (see OPERATOR-DECISION).

## Extra edits (each read in full in the merged tree)

- agent/conversation_compression_deadline.py: carries the fork's `resolve_context_compression_timeouts` (operator-set check, `reconcile_timeouts`). Its AST equals the fork's function. Added the logger it uses. Probe: defaults give (360, 720), explicit 5/50 stays (5, 50).
- agent/conversation_compression_codex.py: the fork's only delta was the warning sign with its emoji selector; carried.
- agent/memory_context.py: carries the fork's "untrusted reference data" note and the matching strip pattern. Its `build_memory_context_block` AST equals the fork's.

Clean-merged siblings that took functions from my files (compressor telemetry, tail, prompt_rules, retry, prune, window; compression checkpoint, feasibility, watermark; memory_manager_tools): compared by function AST. The fork had changed none of the moved functions, so no fork change was lost. I did not read these files in full.

## Registry features

- row 32 (no-first-byte wall budget): `_wall_budget` is reset per turn at agent/turn_context.py:754-755.
- row 45 (inbound platform_message_id on the user row): agent/turn_context.py:676-686 and 927-929, passed at 1571 and 1613.
- row 66 (relay-summed reading not adopted): agent/usage_anchor.py:125-160 (`implausible_prompt_reading`), equal to the fork's copy.

## Fault found by running

`tests/agent/test_redact_conninfo_password.py`: 18 passed on the fork, 3 failed on my first merge. Upstream's new key/value rule ran first and masked an escaped libpq password only up to its first space; the fork's rule then no longer matched, so the rest of the password was printed. `redact_terminal_output` now runs the fork's rule first and leaves `;`-delimited lines to upstream's. 18 passed after the fix.

## Memory callers that must name a profile (lane note)

Listed every call to the memory manager in the fork tree by search and read the ones named here; the CLI ones run in single-profile processes and were not read one by one. On a process serving several profiles a caller without a profile is refused and logged.
- Named: turn start and prefetch (in-turn scope), gateway eviction and cleanup (`_run_release_in_profile_scope`), housekeeping (context carried), background sync (`in_owner_home`).
- Single-profile processes (CLI, kanban workers) fall back to their own home, as before.
- Not proven: the fork's /undo and /redo in the TUI, see FOLLOWUP.

## Checks

    markers (all four tokens) in the 25 files: 0
    py_compile, 25 files: ok
    ruff F821,F811,F823,E9: All checks passed
    function/class/module names against both sides, missing: _SKILL_LINE_PREFIXES, _wait_for_detached_workers (both explained above); upstream-added missing: none
    duplicate function or test names inside a file: 0
    imports of my modules across the tree that do not resolve: 0
    calls to functions defined only in my files, wrong arguments: 5 callers, all in other files, listed under FOLLOWUP

Test files run (bare pytest config, no conftest, because pyproject.toml and conftest.py still hold markers):

    passed: test_redact 317, conninfo_password 18, inner_pass_part 66, json_leaf 31, leak_shapes 89, pass_counter 27, secret_served 27, tracker_credentials 24, truncated_secrets 13, memory_context_dedupe 2
    ssn_otp: 235 passed, 1 failed (imports hermes_cli/config.py, which holds markers)
    test_redaction_registry, test_redact_served_replies_logs, test_redact_whole_vault, test_redact_cards, test_redact_cards_memory: hit marker files of other lanes, no verdict
    not run: my three resolved test files (their imports hold markers)

Probe, not a test: a throwaway tree with other lanes' marker files at upstream's side (tool_dispatch_helpers at the fork's). All 19 source modules and the 3 extra edits import. A script exercised provider claim, caller refusal, turn handles, late tool re-index, hook register/fire/sync-remove, skills index with promoted and compact forms, timeouts and the interrupted close row; all assertions passed. Compression end to end was not exercised.

## FOLLOWUP

FOLLOWUP: agent/agent_init.py (lane 20) needs `initialize_for_agent(say=agent._emit_startup_warning, **_memory_provider_init_kwargs(agent, platform))`; without `say` the user is not told a provider was refused.
FOLLOWUP: agent/agent_runtime_helpers.py (lane 20) needs `steer_user_row(steer_text, agent=agent)`; `agent` is a required keyword on the fork.
FOLLOWUP: hermes_cli/config_defaults.py (lane 12) needs `memory.prefetch_spill_enabled: True`, see OPERATOR-DECISION.
FOLLOWUP: cli-config.yaml.example (lane 16) needs `prefetch_spill_enabled: true` and its comment to match.
FOLLOWUP: tui_gateway/server.py (lane 06) needs a check that `_reload_session_history_from_db` (/undo, /redo) runs inside the session's profile scope; otherwise `on_session_switch` is refused once the TUI serves a second profile.
FOLLOWUP: tests/agent/test_turn_context.py needs the order in `test_memory_turn_start_runs_before_compaction_hooks_and_prefetch` changed to on_turn_start, pre_llm_call, compaction, prefetch_all, with no `pre_llm_call` hook registered. Upstream moved the hooks before compaction.
FOLLOWUP: tests/agent/test_memory_provider_instance_claim.py needs `_emit_startup_warning` on `_stub_agent`, and its `no_tool_injection` fixture to patch agent.memory_manager_tools.
FOLLOWUP: tests/agent/test_image_replay.py line 133 needs `preflight_compressed` dropped; the fork reads `agent._last_compaction_in_place`.
FOLLOWUP: tests/hermes_state/test_runtime_worker_metadata.py lines 116 and 122 need `preflight_compressed` dropped, and `_last_compaction_in_place = False` set before the second call.
FOLLOWUP: tests/gateway/test_canonical_resume_display_projection.py line 44 needs `steer_user_row(..., agent=None)`.

## OPERATOR-DECISION

OPERATOR-DECISION: `memory.prefetch_spill_enabled`. Fork today: recalled memory over `hooks.output_spill.max_chars` (10,000) is written to a file and shortened in the prompt. Upstream's new key defaults to False, which raises that limit to 100,000 characters per turn, replayed on every later turn. R6 keeps the fork's value, but the default is set in lane 12's file. My reader treats a missing key as True; until the lane 12 FOLLOWUP lands, the effective value is upstream's False.
