# Lane 13 (approval), card t_e194a722: resolution ledger

Base (ours) 3307790714c3, theirs 8868ca718caa. Prepass tip 8bab25f6073c, conflict fingerprint cfc9b604 matched the brief.
The commit is not buildable alone: it holds only this lane's files. The assembler applies `lane-13.json`.

## Files

| File | Choice | Why | Residual risk |
|---|---|---|---|
| tools/approval.py | upstream stub, byte for byte | moved to approval/gate.py | none |
| tools/write_approval.py | upstream stub | moved to approval/write_approval.py | none |
| tools/url_safety.py | upstream stub | moved to utils/url_safety.py | none |
| tools/self_repo_guard.py | upstream stub | moved to approval/detection/self_repo_guard.py | none |
| tools/shell_heredoc.py | DELETED | moved to approval/detection/shell_heredoc.py | importers: see FOLLOWUP |
| tools/threat_patterns.py | DELETED | moved to approval/threat_patterns.py | none |
| approval/gate.py | upstream, byte for byte | upstream `_bypass_honoured` covers yolo, unattended -z and mode=off for every gate, which is what the fork's `_gate_bypassed` did | none known |
| approval/detection/patterns.py | upstream plus three fork deltas | (1) inert heredoc bodies are masked before the hardline scan (t_75fdedd4); (2) HERMES_ALLOW_REBOOT downgrade, also in `_hardline_fallback`; (3) the reboot rows in DANGEROUS_PATTERNS, derived from HARDLINE_PATTERNS | see "Hole closed" and OPERATOR-DECISION 1 |
| approval/detection/shell_heredoc.py | upstream plus fork | `_inert_heredoc_ranges` replaces upstream `_inert_heredoc_body_ranges` (no other caller) and also returns the Python bodies; `python_semicolon_chain` (#920, #933); `inert_python_heredoc_bodies` | none known |
| approval/detection/self_repo_guard.py | upstream plus fork | `hint_value` quoting and `_scratch_dir_hint` in the block message | none |
| approval/threat_patterns.py | upstream plus fork | `cat` word boundary in read_secrets | none |
| approval/write_approval.py | upstream plus fork | `_create_preview`, `_DELETED` | none |
| utils/url_safety.py | upstream plus fork | public SENSITIVE_QUERY_PARAM_NAMES, SENSITIVE_PERSIST_PARAM_NAMES, `sensitive_query_param_name` (upstream deleted it as uncalled; the fork's async delegation store calls it) | none |
| agent/secret_scope.py | upstream | env parsing moved to hermes_cli/profile_env.py | none |
| hermes_cli/profile_env.py | upstream minus one name | HERMES_KANBAN_BOARD is not in the exact set (fork #2241); the HERMES_KANBAN_ prefix still matches it | the fork removal has no effect while the prefix is there (it was the same on the base) |
| agent/command_token_source.py | upstream plus fork | `encoding="utf-8"` on the mint subprocess | none |
| agent/redact_vault_values.py | upstream plus fork | fork registry: credential slots, served and op-cache values, JSON guard; `vault_values` includes configured credentials | none known |
| agent/redact.py | both sides | 14 hunks. Fork `keep_phones` became upstream `keep_phone_numbers`. JSON guard sits in `redact_sensitive_text` (git had put it in `redact_credential_shapes` with an undefined `raw`). The fork's cut-off private key pass runs before upstream's partial pass | a cut last key line of plain lower-case letters or digits, 15 characters at most, stays visible; upstream's tests forbid masking it |
| agent/process_bootstrap.py | not touched | the lane table lists it as a candidate home; the fork delta belongs in utils/url_safety.py | none |

Extra edits in files no lane owns:
- agent/persistent_reasoning.py: `_SECRET_SCOPE` is gone; reads `current_secret_scope_home()`. The old import failed closed and counted every profile as routed.
- tools/web_pdf_local.py: imports utils.url_safety.
- Tests, import repoints only: tests/cron/test_lifecycle_guard_heredoc_data.py (its stub also accepts upstream's new keyword), tests/hermes_cli/test_kanban_linear_comment_attribution.py, tests/hermes_cli/test_kanban_linear_egress_process_independent.py, tests/plugins/memory/test_mem0_selfhost.py, tests/test_p2_backfill_small.py, tests/tools/test_browser_vault_cards.py, tests/tools/test_guard_judges_target.py, tests/tools/test_read_secrets_cat_word_boundary.py (cron table is now cron.prompt_scan), tests/tools/test_web_extract_local_pdf.py, tests/agent/test_credential_redaction_rotation.py.
- tests/tools/test_approval_mode_off_bypass.py: rewritten against upstream's `_bypass_honoured`; the old AST check for hand-rolled yolo tests is dropped with its subject.
- tests/approval/test_approval_config_readonly.py: allows 4 or 5 reads; upstream's first allowlist read also seeds a baseline.
- tests/agent/test_redact_structured.py (upstream test): it expected whole-document redaction to corrupt JSON. The fork's JSON guard keeps it valid, so the case now asserts valid JSON with the secret gone.
- tests/agent/test_redact_json_leaf.py (fork test): two upstream call sites are now listed as reviewed, one each in agent/trajectory.py and tools/mcp/policy.py. Changing trajectory to the per-leaf helper was tried and leaked an `x-api-key` value, so the site stays as upstream wrote it.
- tests/approval/test_heredoc_command_floors.py and tests/approval/test_heredoc_floor_union.py (upstream tests, one test each): see OPERATOR-DECISION 1.

## Hole closed in run 3

The first merge of the fork's `_mask_data_heredoc_bodies` blanked the heredoc terminator line as well. Upstream's scanner then paired the opener with nothing, and a command AFTER the heredoc was not scanned: a `cat` heredoc followed by `nice reboot` was not hardline. Upstream tests caught it. The mask now keeps the terminator line, which is upstream's own rule in `mask_heredoc_bodies_for_shell_scan`.
Also changed: the fork's reboot rows in DANGEROUS_PATTERNS now match only when HERMES_ALLOW_REBOOT is set. Unset, the hardline scan answers for them and the verdicts equal upstream's.

## Hole closed in run 4

The hardline floor (fork) and the dangerous layer (upstream) each skip an inert heredoc body and each relied on the other to read it. Merged, `cat > notes.md` with a quoted heredoc whose body holds a root delete, mkfs or reboot was approved with no prompt. Measured with `check_all_command_guards` on three trees: the base asks, upstream refuses, the merge approved. `_iter_dangerous_descriptions` now runs the floor's rules over the hidden body (`_detect_hardline_command(read_data_bodies=True)`) and reports a match, so the merge asks, as the fork does. Harmless bodies still pass. A body with a non-root recursive delete or a curl piped to a shell passes with no prompt, which is upstream's behaviour; the base asked. See OPERATOR-DECISION 2.

## Moved functions (16 of 16)

- `_GLOBAL_ENV_EXACT`: hermes_cli/profile_env.py, fork removal of HERMES_KANBAN_BOARD kept.
- `register_vault_redaction_value`, `redact_registered_vault_values`: agent/redact_vault_values.py, fork body.
- `_yolo_active`, `is_approval_bypass_active_for_session`, `_run_approval_gate`, `check_dangerous_command`, `check_all_command_guards`, `check_execute_code_guard`: approval/gate.py, upstream body; the fork change (mode=off honoured by every gate) is upstream's `_bypass_honoured`.
- `skill_pending_diff`, `_fold_staged`: approval/write_approval.py, fork delta carried.
- `_PATTERNS`: approval/threat_patterns.py, fork delta carried.
- `sensitive_query_param_name`: utils/url_safety.py, kept.
- `_scan_heredoc_command_unit`: approval/detection/shell_heredoc.py, upstream body; the fork's owner_end and owner_piped became the `semicolon_chain` argument of `_heredoc_feeds_only_inert_owner`.
- `strip_inert_heredoc_bodies`: approval/detection/shell_heredoc.py, both keyword arguments.
- `_block_message`: approval/detection/self_repo_guard.py, fork delta carried.

## Registry features

- Row 4, cron-subagent approval gate reads ContextVar not raw env [absorbed]: approval/context.py `_is_cron_approval_context` is upstream's and gate.py uses it. Its test, tests/tools/test_cron_subagent_session.py (lane 49 repoints it), fails here on `set_cron_session` and `is_cron_session` missing from gateway/session_context.py; lane 34's wip branch has both. NOT proved by a test in this lane.

## Fork behaviour and the test that guards it

- Hardline scan ignores inert heredoc bodies: tests/tools/test_guard_judges_target.py
- A floor match hidden in an inert heredoc body still asks: tests/approval/test_heredoc_floor_union.py `test_dropped_multiline_body_keeps_only_its_terminator`
- A command after a heredoc is still scanned: tests/approval/test_heredoc_floor_union.py, tests/approval/test_hardline_floor_false_positives.py
- HERMES_ALLOW_REBOOT downgrade: tests/approval/test_hardline_blocklist.py
- mode=off honoured by every gate: tests/tools/test_approval_mode_off_bypass.py
- Python heredoc bodies and `;` chains in the lifecycle guard: tests/cron/test_lifecycle_guard_python_heredoc_parity.py
- `cat` word boundary: tests/tools/test_read_secrets_cat_word_boundary.py
- Staged create preview: tests/tools/test_skill_manager_neardup.py (lane 22 repoints it)
- Clone hint quoting: tests/hermes_cli/test_cli_hint.py, tests/test_p2_backfill_small.py
- Credential registry and rotation: tests/agent/test_credential_redaction_rotation.py, tests/secret_sources/test_applied_secret_redaction.py
- Cut-off private keys: tests/agent/test_redact_truncated_secrets.py
- JSON guard: tests/agent/test_redact_ssn_otp.py, tests/agent/test_redact_json_leaf.py

NO-GUARD: utils/url_safety.py SENSITIVE_PERSIST_PARAM_NAMES and `sensitive_query_param_name`: no test names them.
NO-GUARD: agent/redact_vault_values.py `registered_redaction_max_len`: no test names it.
NO-GUARD: hermes_cli/profile_env.py without HERMES_KANBAN_BOARD in the exact set: no test found.
NO-GUARD: agent/command_token_source.py utf-8 decoding: tests/agent/test_command_token_source.py exists; whether a case fails without the encoding was not checked.

OPERATOR-DECISION 1: a quoted-delimiter heredoc body holding a root delete inside a nested substitution. Upstream's test wants the hardline scan to read it as text; the fork (t_75fdedd4) drops it, because the shell never runs it. Kept the fork's behaviour and edited one test in each of two upstream files: test_heredoc_command_floors.py, and test_heredoc_floor_union.py (`test_dropped_multiline_body_keeps_only_its_terminator`, a plain root delete in the body). The result is an approval prompt instead of upstream's hard refusal; it is never silent.

OPERATOR-DECISION 2: `cat > file` with a quoted heredoc whose body holds a non-root recursive delete or a curl piped to a shell. The base asked, upstream passes it as data. Kept upstream's behaviour, because its own tests require it (body text of a data heredoc is not a command). A body written to a script name (`x.sh`) still asks. To go back to asking: scan the raw command as well in `_iter_dangerous_descriptions`.

## Follow-ups for the assembler

- FOLLOWUP: agent/home_deletion_guard.py line 801: the import of `strip_inert_heredoc_bodies` must come from approval.detection.shell_heredoc. DONE on lane 50's branch (f0b673ad89d); without it the import fails, because tools/shell_heredoc.py is deleted.
- FOLLOWUP: cron/lifecycle_guard.py (lane 19) must keep `_mask_python_data_strings` and `_writes_then_runs`; approval/detection/patterns.py imports both. Present in lane 19's wip branch (de643dcb6f0); its final branch did not exist yet.
- FOLLOWUP: cron/lifecycle_guard.py `contains_gateway_lifecycle_command` (lane 19) returns True for a harmless substitution nested 32 deep, and for a 40-deep one inside a quoted heredoc. Two cases of tests/approval/test_approval_detection_backtracking.py fail on it, also with lane 19's wip file in place.
- FOLLOWUP: plugins/memory/mem0/__init__.py line 38: `from tools.daemon_pool import DaemonThreadPoolExecutor` becomes `from agent.daemon_pool import DaemonThreadPoolExecutor`. tests/plugins/memory/test_mem0_selfhost.py cannot be collected without it.
- FOLLOWUP: tools/file_operations_lint_shell.py line 19: `from tools.file_operations_common import LintResult` becomes `from tools.builtin.files.models import LintResult`.
- FOLLOWUP: fork-only tests that no lane owns still do `from tools import process_registry`; the module is now terminal_backends.process_registry: tests/cron/test_lifecycle_guard_budget_refusal_text.py line 30, tests/cron/test_lifecycle_guard_command_position.py line 312, tests/tools/test_terminal_guard_local_script_read.py line 73, tests/tools/test_terminal_guard_spillover_json_read.py line 29.
- Checked on the branches on 2026-12-23 after 03:20 PST, the edits this lane needs are there: lane 22 (`keep_phone_numbers=True` in agent/memory_manager.py, write_approval repoints), lane 17 (tools/browser_tool.py imports), lane 08 (tests/hermes_cli/test_cli_hint.py import). On wip branches only, final ones not up yet: lane 06 (tools/async_delegation_store.py imports utils.url_safety), lane 30 (`\bcat` in cron/prompt_scan.py), lane 34 (`set_cron_session`, `is_cron_session`).

## Checks before the push

- Conflict markers (all four tokens): 0 in 37 files.
- Python parses and compiles: 37 of 37. No data files in this lane.
- Duplicated function, class or test names in one scope: none.
- agent/redact.py: every fork-only name below has a definition in another module of the merged tree, except `_JSON_FLAG_VALUES`, `_mask_control_split_tokens`, `_mask_prefix_match`, `_vault_scope`. Those four, and `submit_pending`, `_strip_inline_comment`, `_is_process_home`, were on the merge base, upstream removed them, and nothing uses them. `_gate_bypassed` (fork) became upstream's `_bypass_honoured`.
- Function names against both sides (names.py output; the fork side is the old path):

```
agent/redact.py: names 250; upstream-only missing []; fork-only missing ['=SECRET_HEADER_NAME_LIST', '=_APPROVAL_BLANK_GLYPHS', '=_APPROVAL_BLANK_RE', '=_APPROVAL_NON_ASCII_RE', '=_APPROVAL_PAD_RE', '=_APPROVAL_SAME_CHAR_RUN_RE', '=_APPROVAL_SPACE', '=_AUTH_HEADER_RE', '=_CONNSTR_GATE', '=_CONNSTR_SECRET_KEY_RE', '=_CONTROL_CHARS_RE', '=_CREDENTIAL_REDACTION_VALUES', '=_DSN_PW_PLACEHOLDER_RE', '=_EXACT_MASK_OUTSIDE_ESCAPE_RE', '=_JSON_FLAG_VALUES', '=_LINE_NUMBER_GUTTER', '=_PROSE_BIDI_CONTROLS', '=_SECRET_CFG_NAMES', '=_SECRET_HEADER_NAMES', '=_SECRET_HEADER_RE', '=_TOKEN_BODY_CHARS', '=_USERINFO_PLACEHOLDER_WORDS', '=_VAULT_REDACTION_LOCK', '=_VAULT_REDACTION_MAX_PER_PROFILE', '=_VAULT_REDACTION_VALUES', '=_YAML_CFG_NAMES', '=_ZHIPU_API_KEY_RE', '_command_segments', '_escape_approval_run', '_exact_json_guard', '_exact_masker', '_is_under_hermes_home', '_is_userinfo_placeholder', '_mask_control_split_tokens', '_mask_prefix_match', '_pattern_structure', '_redaction_forms', '_skip_char_class', '_unbounded_quantifier_follows', '_vault_bucket_add_locked', '_vault_scope', 'clear_vault_redaction_values', 'redact_cdp_url', 'redact_registered_vault_values', 'register_credential_redaction_value', 'register_vault_redaction_value', 'registered_redaction_max_len', 'sanitize_command_for_display']; duplicates []
agent/redact_vault_values.py: names 17; upstream-only missing []; fork-only missing []; duplicates []
approval/gate.py: names 136; upstream-only missing []; fork-only missing ['=_pending', '_gate_bypassed', '_get_approval_mode', 'submit_pending']; duplicates []
approval/detection/patterns.py: names 172; upstream-only missing []; fork-only missing []; duplicates []
approval/detection/shell_heredoc.py: names 21; upstream-only missing ['_inert_heredoc_body_ranges']; fork-only missing []; duplicates []
approval/write_approval.py: names 33; upstream-only missing []; fork-only missing []; duplicates []
utils/url_safety.py: names 78; upstream-only missing []; fork-only missing []; duplicates []
approval/detection/self_repo_guard.py: names 51; upstream-only missing []; fork-only missing []; duplicates []
approval/threat_patterns.py: names 23; upstream-only missing []; fork-only missing []; duplicates []
agent/secret_scope.py: names 29; upstream-only missing []; fork-only missing ['=_ENV_FILE_CACHE', '=_ENV_FILE_CACHE_LOCK', '=_ENV_FILE_CACHE_MAX', '=_GLOBAL_ENV_EXACT', '=_GLOBAL_ENV_PREFIXES', '=_SECRET_SCOPE', '_BoundScope', '_decode_env_bytes', '_is_global_env', '_is_process_home', '_parse_env_text', '_strip_inline_comment', 'invalidate_env_file_cache', 'load_env_file']; duplicates []
agent/command_token_source.py: names 12; upstream-only missing []; fork-only missing []; duplicates []
hermes_cli/profile_env.py: names 13; upstream-only missing []; fork-only missing []; duplicates []
agent/persistent_reasoning.py: names 33; upstream-only missing []; fork-only missing []; duplicates []
tools/web_pdf_local.py: names 31; upstream-only missing []; fork-only missing []; duplicates []
tests/agent/test_credential_redaction_rotation.py: names 10; upstream-only missing []; fork-only missing []; duplicates []
tests/approval/test_approval_config_readonly.py: names 5; upstream-only missing []; fork-only missing []; duplicates []
tests/approval/test_execution_flag_detection.py: names 20; upstream-only missing []; fork-only missing []; duplicates []
tests/approval/test_hardline_blocklist.py: names 57; upstream-only missing []; fork-only missing []; duplicates []
tests/cron/test_lifecycle_guard_heredoc_data.py: names 11; upstream-only missing []; fork-only missing []; duplicates []
tests/hermes_cli/test_kanban_linear_comment_attribution.py: names 35; upstream-only missing []; fork-only missing []; duplicates []
tests/hermes_cli/test_kanban_linear_egress_process_independent.py: names 9; upstream-only missing []; fork-only missing []; duplicates []
tests/plugins/memory/test_mem0_selfhost.py: names 78; upstream-only missing []; fork-only missing []; duplicates []
tests/test_p2_backfill_small.py: names 5; upstream-only missing []; fork-only missing []; duplicates []
tests/tools/test_approval_mode_off_bypass.py: names 6; upstream-only missing []; fork-only missing ['=APPROVAL_PY', '_yolo_boolop_sites', 'test_no_handrolled_yolo_bypass_outside_the_canonical_helper']; duplicates []
tests/tools/test_browser_vault_cards.py: names 30; upstream-only missing []; fork-only missing []; duplicates []
tests/tools/test_guard_judges_target.py: names 12; upstream-only missing []; fork-only missing []; duplicates []
tests/tools/test_kanban_redaction.py: names 13; upstream-only missing []; fork-only missing []; duplicates []
tests/tools/test_read_secrets_cat_word_boundary.py: names 10; upstream-only missing []; fork-only missing []; duplicates []
tests/tools/test_web_extract_local_pdf.py: names 37; upstream-only missing []; fork-only missing []; duplicates []
tests/agent/test_redact_structured.py: names 20; upstream-only missing ['test_secret_is_removed_when_whole_document_redaction_corrupts_json']; fork-only missing []; duplicates []
```

## Tests

Run on msa2-1 in the staged merge tree with other lanes' wip files overlaid (19, 21, 22, 26 and a scaffold taking upstream's side elsewhere), one file at a time through test-gate, sandboxed HOME, HERMES_HOME unset. 259 files have a result: 188 green, 71 red. The approval and lifecycle-guard files were re-run after the last product edit; the other files ran before it. No red was compared with the base.

Red or not collected:

| Test file | Result | Class |
|---|---|---|
| tests/hermes_cli/test_kanban_linear_comment_attribution.py | 25 failed, 9 passed | `_production_state_roots` missing from hermes_state; another lane |
| tests/hermes_cli/test_kanban_linear_egress_process_independent.py | 4 failed | `_production_state_roots` missing from hermes_state; another lane |
| tests/plugins/memory/test_mem0_selfhost.py | 1 error | not collected: tools.daemon_pool import, see FOLLOWUP |
| tests/test_p2_backfill_small.py | 3 failed, 2 passed | other files: hermes_cli.web_server `_session_db_heavy_read_semaphore`, tools.openrouter_client, gateway/code_skew.py |
| tests/tools/test_browser_vault_cards.py | 1 error | not collected: VaultItemMeta `category` |
| tests/tools/test_kanban_redaction.py | 12 errors | `_production_state_roots` missing from hermes_state (setup error). This lane's merged test file is therefore NOT proved |
| tests/tools/test_read_secrets_cat_word_boundary.py | 1 failed, 28 passed | lane 30: the scaffold's cron/prompt_scan.py lacks `\bcat`; lane 30's wip has it |
| tests/tools/test_web_extract_local_pdf.py | 3 failed, 13 passed, 2 skipped | the vendor path of web_extract returns no `results`; the local PDF cases pass. Not traced |
| tests/tools/test_cron_subagent_session.py | 1 error | not collected: imports tools.approval; lane 49 repoints it |
| tests/agent/test_codex_app_server_redaction.py | 2 failed, 2 passed, 1 warning | lane 45: `mask_cards_for_tool` missing from agent/tool_dispatch_helpers.py |
| tests/agent/test_compaction_signing_material_redaction.py | 1 failed, 21 passed | lane 31: `_SUMMARY_REFUSALS` missing from agent/context_compressor.py |
| tests/agent/test_redact_cards.py | 52 failed, 59 passed, 2 skipped | lane 45: `mask_cards_for_tool`; the other assertion reds not traced one by one |
| tests/agent/test_redact_cards_memory.py | 4 failed, 7 passed | lane 28: `_memory_prefetch` missing from agent/turn_context.py; two assertion reds not traced |
| tests/agent/test_redact_served_replies_logs.py | 13 failed, 9 passed, 1 warning | other lanes. With hermes_logging.py (lane 02), config_defaults.py (lane 03) and gateway/session_context.py (lane 34 wip) overlaid: 10 failed, 12 passed, and the log-line tests that use this lane's formatter pass. The 10 left are the stored-row half: the store writer (lane 23) and `hermes_state.SessionDB` methods upstream removed, so the test needs a port |
| tests/agent/test_redact_telegram_boundary.py | 1 failed, 231 passed | lane 30: `_job_script_kwargs` missing from cron/scheduler.py |
| tests/agent/test_redact_whole_vault.py | 5 failed, 28 passed | lane 45: `mask_cards_for_tool`; three assertion reds not traced |
| tests/agent/test_secret_scope_tier1_migration.py | 5 failed, 20 passed | tools/openrouter_client.py is gone in the merged tree; owner not looked up |
| tests/agent/test_vault_backends.py | 3 failed, 7 passed | VaultItemMeta has no `category`; no lane owns agent/vault_backends.py |
| tests/approval/test_approval_detection_backtracking.py | 2 failed, 16 passed | lane 19: see FOLLOWUP |
| tests/approval/test_tool_policy.py | 6 failed, 43 passed | lane 31: `_splice_surrogates` missing from agent/message_sanitization.py |
| tests/cron/test_cron_jobs_error_redaction.py | 3 failed, 12 passed | lane 30: `_apply_capped_verdict` missing from cron/scheduler.py; two assertion reds not traced |
| tests/cron/test_cron_recovery_secret_scope.py | 5 failed | lane 30: `_apply_capped_verdict` |
| tests/hermes_cli/test_cli_hint.py | 10 failed, 125 passed, 1 warning | one red is the stale import lane 08 fixed; the others (exit summary prints no resume hint) are outside this lane, not traced |
| tests/cron/test_lifecycle_guard_budget_refusal_text.py | 5 errors | stale import, see FOLLOWUP |
| tests/cron/test_lifecycle_guard_command_position.py | 1 failed, 98 passed | stale import, see FOLLOWUP |
| tests/cron/test_lifecycle_guard_regressions.py | 4 failed, 10 passed | `cron status` text, not the guard; probably lane 30 (hermes_cli/cron.py), not traced |
| tests/tools/test_approval_sensitive_home_writes.py | 1 failed, 145 passed | tools.file_operations_common import, see FOLLOWUP |
| tests/tools/test_terminal_guard_local_script_read.py | 17 errors | stale import, see FOLLOWUP |
| tests/tools/test_terminal_guard_spillover_json_read.py | 18 errors | stale import, see FOLLOWUP |

42 files under tests/gateway/ all fail in setup: `TEST_PLACEMENT_ROOT_RECEIPT` is missing from tests/conftest.py (lane 02). Not run in effect:

- tests/gateway/relay/test_relay_approval_owner_admins.py
- tests/gateway/test_adapter_authz_secret_scope.py
- tests/gateway/test_adapter_startup_secret_scope.py
- tests/gateway/test_api_server_multiplex_secret_scope.py
- tests/gateway/test_api_server_redact_error_text.py
- tests/gateway/test_approval_answer_slash_gate.py
- tests/gateway/test_approval_card_ids_across_restart.py
- tests/gateway/test_approval_card_publication_window.py
- tests/gateway/test_approval_card_request_binding.py
- tests/gateway/test_approval_delivery_observability.py
- tests/gateway/test_approval_prompt_redaction.py
- tests/gateway/test_approval_requester_binding.py
- tests/gateway/test_approval_requester_binding_policy.py
- tests/gateway/test_approval_requester_binding_shared_turns.py
- tests/gateway/test_approval_requester_folded_follow_up.py
- tests/gateway/test_approval_requester_queued_follow_up.py
- tests/gateway/test_approval_timeout_notice.py
- tests/gateway/test_authority_busy_plaintext_approval.py
- tests/gateway/test_background_approval_transport.py
- tests/gateway/test_chat_completions_approval.py
- tests/gateway/test_config_secret_scope.py
- tests/gateway/test_discord_approval_lifecycle.py
- tests/gateway/test_discord_exec_approval_content.py
- tests/gateway/test_email_secret_scope.py
- tests/gateway/test_exec_approval_cutting_text_prompt.py
- tests/gateway/test_exec_approval_deny_only_renderers.py
- tests/gateway/test_exec_approval_text_fallback_split_cap.py
- tests/gateway/test_exec_approval_timeout_notice.py
- tests/gateway/test_exec_approval_why_line.py
- tests/gateway/test_kanban_auto_decompose_secret_scope.py
- tests/gateway/test_kanban_dispatch_tick_secret_scope.py
- tests/gateway/test_matrix_approval_reaction_fail_closed.py
- tests/gateway/test_matrix_exec_approval.py
- tests/gateway/test_plaintext_approval_routing.py
- tests/gateway/test_shared_approval_audience.py
- tests/gateway/test_slack_approval_buttons.py
- tests/gateway/test_standalone_send_redaction.py
- tests/gateway/test_stream_consumer_long_secret_holdback.py
- tests/gateway/test_stream_consumer_secret_holdback.py
- tests/gateway/test_telegram_approval_buttons.py
- tests/gateway/test_telegram_error_redaction.py
- tests/gateway/test_whatsapp_multiplex_secret_scope.py

Green:

- tests/agent/test_credential_redaction_rotation.py: 7 passed
- tests/approval/test_approval_config_readonly.py: 3 passed
- tests/approval/test_execution_flag_detection.py: 80 passed, 2 skipped
- tests/approval/test_hardline_blocklist.py: 385 passed
- tests/cron/test_lifecycle_guard_heredoc_data.py: 28 passed
- tests/tools/test_approval_mode_off_bypass.py: 3 passed
- tests/tools/test_guard_judges_target.py: 52 passed
- tests/agent/test_redact.py: 313 passed
- tests/agent/test_redact_structured.py: 38 passed
- tests/agent/test_redact_truncated_secrets.py: 13 passed
- tests/secret_sources/test_applied_secret_redaction.py: 13 passed
- tests/acp_adapter/test_approval_isolation.py: 4 passed
- tests/agent/redaction/test_cdp_path.py: 32 passed
- tests/agent/redaction/test_exact_stream_previous_release.py: 1 passed
- tests/agent/redaction/test_field_dumps.py: 74 passed
- tests/agent/test_approval_display_sanitize.py: 5 passed
- tests/agent/test_compaction_redaction_boundaries.py: 8 passed
- tests/agent/test_credential_pool_error_redaction.py: 4 passed
- tests/agent/test_credential_pool_opaque_key_redaction.py: 2 passed
- tests/agent/test_env_loader_secret_sources.py: 18 passed
- tests/agent/test_memory_sync_redaction.py: 17 passed
- tests/agent/test_reasoning_persistence_redaction.py: 5 passed
- tests/agent/test_redact_assignment_gate.py: 2 passed
- tests/agent/test_redact_cli_flag_context.py: 28 passed
- tests/agent/test_redact_conninfo_password.py: 18 passed
- tests/agent/test_redact_control_split.py: 22 passed
- tests/agent/test_redact_cookies.py: 2 passed
- tests/agent/test_redact_credential_stores.py: 50 passed
- tests/agent/test_redact_db_url_query.py: 95 passed
- tests/agent/test_redact_discord.py: 30 passed
- tests/agent/test_redact_gemini_aq.py: 8 passed
- tests/agent/test_redact_header_references.py: 3 passed
- tests/agent/test_redact_headers.py: 3 passed
- tests/agent/test_redact_inner_pass_part.py: 66 passed
- tests/agent/test_redact_json_leaf.py: 31 passed
- tests/agent/test_redact_leak_shapes.py: 191 passed
- tests/agent/test_redact_log_record_injection.py: 76 passed
- tests/agent/test_redact_log_urls.py: 9 passed
- tests/agent/test_redact_non_secret_shapes.py: 26 passed
- tests/agent/test_redact_numeric_credentials.py: 8 passed
- tests/agent/test_redact_overlapping_prefix_matches.py: 15 passed
- tests/agent/test_redact_pass_counter.py: 27 passed
- tests/agent/test_redact_secret_served.py: 27 passed
- tests/agent/test_redact_secret_sources.py: 8 passed
- tests/agent/test_redact_secret_sources_lifecycle.py: 11 passed
- tests/agent/test_redact_sendgrid.py: 11 passed
- tests/agent/test_redact_spaced_cfg.py: 43 passed
- tests/agent/test_redact_ssn_otp.py: 236 passed
- tests/agent/test_redact_tavily_keys.py: 2 passed
- tests/agent/test_redact_tracker_credentials.py: 24 passed
- tests/agent/test_redact_webhooks.py: 44 passed
- tests/agent/test_redaction_registry.py: 20 passed
- tests/agent/test_secret_scope.py: 35 passed
- tests/agent/test_secret_scope_dotenv_expansion.py: 2 passed
- tests/agent/test_secret_scope_env_cache.py: 3 passed
- tests/agent/test_secret_scope_pinned_launch_home.py: 2 passed
- tests/agent/test_secret_scope_tokenizer.py: 1 passed
- tests/agent/test_secret_scope_user_message.py: 1 passed
- tests/agent/test_tool_call_arg_no_redaction.py: 1 passed
- tests/agent/test_vault_backend_browser.py: 16 passed
- tests/approval/test_allowlist_legacy_config.py: 2 passed
- tests/approval/test_allowlist_quoted_metachars.py: 87 passed
- tests/approval/test_approval.py: 166 passed
- tests/approval/test_approval_ansi_c_quoting.py: 29 passed
- tests/approval/test_approval_applescript_documents.py: 132 passed
- tests/approval/test_approval_boundary_facts.py: 14 passed
- tests/approval/test_approval_bun_deno_eval.py: 27 passed
- tests/approval/test_approval_cancelled_attribution.py: 5 passed
- tests/approval/test_approval_carriers.py: 156 passed
- tests/approval/test_approval_content_rule_keys.py: 6 passed
- tests/approval/test_approval_deny_rules.py: 101 passed
- tests/approval/test_approval_detached_fork.py: 2 passed
- tests/approval/test_approval_fetch_exec_shapes.py: 69 passed
- tests/approval/test_approval_gateway_wait_coalesce_race.py: 4 passed
- tests/approval/test_approval_gateway_wait_identity.py: 3 passed
- tests/approval/test_approval_gateway_wait_late_choice.py: 8 passed
- tests/approval/test_approval_git_force_push.py: 73 passed
- tests/approval/test_approval_git_global_options.py: 67 passed
- tests/approval/test_approval_git_option_spellings.py: 147 passed
- tests/approval/test_approval_global_flag_scan.py: 6 passed
- tests/approval/test_approval_grep_in_substitution.py: 18 passed
- tests/approval/test_approval_hermes_config_set.py: 48 passed
- tests/approval/test_approval_hermes_home_floor.py: 96 passed
- tests/approval/test_approval_hermes_home_spellings.py: 156 passed, 1 skipped
- tests/approval/test_approval_hook_session_id.py: 3 passed
- tests/approval/test_approval_interrupt.py: 2 passed
- tests/approval/test_approval_launchctl_performance.py: 1 passed
- tests/approval/test_approval_mode_parity.py: 6 passed
- tests/approval/test_approval_pipe_shell.py: 8 passed
- tests/approval/test_approval_preapproved_only.py: 12 passed
- tests/approval/test_approval_profile_config_paths.py: 10 passed
- tests/approval/test_approval_prompt_expansion.py: 61 passed
- tests/approval/test_approval_prompt_reason.py: 6 passed
- tests/approval/test_approval_quoted_words.py: 43 passed
- tests/approval/test_approval_redirect_segments.py: 38 passed
- tests/approval/test_approval_registry_mkdir_aliases.py: 1 passed
- tests/approval/test_approval_registry_writes.py: 36 passed
- tests/approval/test_approval_reverse_shell.py: 65 passed
- tests/approval/test_approval_scan_budget_prompt.py: 9 passed
- tests/approval/test_approval_scan_fallback_coverage.py: 33 passed
- tests/approval/test_approval_scan_incomplete_human_only.py: 19 passed
- tests/approval/test_approval_sql_delete_where.py: 23 passed
- tests/approval/test_approval_timeout_overflow.py: 4 passed
- tests/approval/test_approval_unattended_presence.py: 13 passed
- tests/approval/test_approval_upload_flag_owner.py: 47 passed
- tests/approval/test_approval_user_summary.py: 4 passed
- tests/approval/test_approval_variation_selectors.py: 21 passed
- tests/approval/test_approval_windows.py: 226 passed
- tests/approval/test_approval_windows_hardline_scripts.py: 113 passed
- tests/approval/test_approval_yolo.py: 2 passed
- tests/approval/test_clarify_gateway.py: 23 passed
- tests/approval/test_command_guards.py: 15 passed
- tests/approval/test_cron_approval_mode.py: 22 passed
- tests/approval/test_cron_not_interactive.py: 2 passed
- tests/approval/test_denial_circuit_breaker.py: 5 passed
- tests/approval/test_docker_daemon_redirect.py: 6 passed
- tests/approval/test_docker_destruction_approval.py: 40 passed
- tests/approval/test_gnu_long_option_abbreviation_bypass.py: 2 passed
- tests/approval/test_guard_invariants.py: 11 passed
- tests/approval/test_hardline_carried_eval_cap.py: 4 passed
- tests/approval/test_hardline_cmdpos_backtracking.py: 3 passed
- tests/approval/test_hardline_command_carriers.py: 57 passed
- tests/approval/test_hardline_floor_false_positives.py: 73 passed
- tests/approval/test_hardline_redirect_prefix.py: 30 passed
- tests/approval/test_hardline_wrapper_grammar.py: 31 passed
- tests/approval/test_hardline_wrappers_attached.py: 34 passed
- tests/approval/test_heredoc_command_floors.py: 104 passed
- tests/approval/test_heredoc_floor_union.py: 105 passed
- tests/approval/test_permanent_allowlist_live_reload.py: 4 passed
- tests/approval/test_permanent_allowlist_reconcile.py: 5 passed
- tests/approval/test_plugin_escalation_unattended_deny.py: 3 passed
- tests/approval/test_reload_mcp_consent.py: 36 passed
- tests/approval/test_self_repo_guard.py: 136 passed
- tests/approval/test_self_repo_guard_previous_release.py: 2 passed
- tests/approval/test_shell_bypass_denylist.py: 33 passed
- tests/approval/test_single_query_approval_mode.py: 23 passed
- tests/approval/test_single_query_lineage.py: 2 passed
- tests/approval/test_slash_confirm.py: 6 passed
- tests/approval/test_smart_approval_comments.py: 2 passed
- tests/approval/test_smart_approval_injection.py: 13 passed
- tests/approval/test_smart_approval_multiline.py: 36 passed
- tests/approval/test_smart_approval_policy.py: 5 passed
- tests/approval/test_smart_approval_reasoning.py: 3 passed
- tests/approval/test_ssh_remote_power.py: 21 passed
- tests/approval/test_threat_patterns.py: 75 passed
- tests/approval/test_threat_patterns_chunk_edges.py: 14 passed
- tests/approval/test_translate_execute_context.py: 2 passed
- tests/approval/test_unattended_context_stack.py: 7 passed
- tests/approval/test_unattended_remote_vcs.py: 62 passed
- tests/approval/test_wrapper_paths.py: 105 passed
- tests/approval/test_yolo_mode.py: 7 passed
- tests/context_engine/test_lcm_tool_result_secret_masking.py: 16 passed
- tests/cron/test_cron_delivery_redaction.py: 5 passed
- tests/cron/test_external_worker_secret_sources.py: 1 passed
- tests/cron/test_lifecycle_guard_python_heredoc_parity.py: 67 passed
- tests/cron/test_primary_routes_secret_scope.py: 5 passed
- tests/e2e/core/security/test_profile_secret_scope.py: 3 passed
- tests/hermes_cli/test_approval_transport.py: 23 passed
- tests/hermes_cli/test_approvals_suggest.py: 82 passed
- tests/hermes_cli/test_approvals_test.py: 19 passed
- tests/hermes_cli/test_config_redacted_credentials.py: 26 passed
- tests/hermes_cli/test_dashboard_plugin_routes_secret_scope.py: 3 passed
- tests/agent/test_trajectory_persistence_redaction.py: 2 passed
- tests/agent/test_trajectory_file_locking.py: 2 passed
- tests/cron/test_lifecycle_guard_heredoc_walk.py: 26 passed
- tests/cron/test_lifecycle_guard_heredoc_written_script.py: 29 passed
- tests/tools/test_terminal_heredoc_background_guard.py: 39 passed
- tests/cron/test_lifecycle_guard_bootstrap_existing_plist.py: 35 passed
- tests/cron/test_lifecycle_guard_budget.py: 14 passed
- tests/cron/test_lifecycle_guard_directory_open.py: 3 passed
- tests/cron/test_lifecycle_guard_directory_reference.py: 4 passed
- tests/cron/test_lifecycle_guard_interpreter_mentions.py: 12 passed
- tests/cron/test_lifecycle_guard_live_db.py: 7 passed
- tests/cron/test_lifecycle_guard_nonexecutable_data_file.py: 7 passed
- tests/cron/test_lifecycle_guard_p1_regressions.py: 38 passed
- tests/cron/test_lifecycle_guard_prism_findings.py: 121 passed
- tests/cron/test_lifecycle_guard_profile_scan.py: 3 passed
- tests/cron/test_lifecycle_guard_python_body_oversized.py: 12 passed
- tests/cron/test_lifecycle_guard_reader_process.py: 19 passed
- tests/cron/test_lifecycle_guard_self_aware_targets.py: 74 passed
- tests/cron/test_lifecycle_guard_shell_noexec.py: 32 passed
- tests/tools/test_approval_answer_allowlist.py: 15 passed
- tests/tools/test_approval_lifecycle_guard_parity.py: 2 passed
- tests/tools/test_approval_outcome_parity.py: 1 passed
- tests/tools/test_approval_plugin_hooks.py: 24 passed
- tests/tools/test_approval_provenance.py: 12 passed
- tests/hermes_cli/test_approvals_command.py: 6 passed
- tests/tools/test_terminal_guard_command_position.py: 149 passed

Not run (operator ruling 01:20 PST: no chasing of tests; the repair wave runs them): 573 more files that name this lane's modules.

- tests/hermes_cli/test_model_picker_secret_scope.py
- tests/hermes_cli/test_plugin_redact_text.py
- tests/hermes_cli/test_redact_config_bridge.py
- tests/hermes_cli/test_secret_snapshot.py
- tests/hermes_cli/test_secret_source_bootstrap.py
- tests/hermes_cli/test_secret_source_refresh_launch_scope.py
- tests/hermes_cli/test_web_server_plugin_secret_scope.py
- tests/monitoring/test_export_redaction.py
- tests/plugins/test_scoped_secret_readers_fail_closed.py
- tests/plugins/test_secret_scope_plugin_families.py
- tests/tools/test_browser_secret_exfil.py
- tests/tools/test_browser_vault.py
- tests/tools/test_browser_vault_origin_guard.py
- tests/tools/test_browser_vault_plugin_isolation.py
- tests/tools/test_browser_vault_preview.py
- tests/tools/test_builtin_browser_secret_exfil.py
- tests/tools/test_cli_approval_exec_ask_leak.py
- tests/tools/test_code_execution_output_redaction.py
- tests/tools/test_code_execution_spill_redact.py
- tests/tools/test_computer_use_approval_isolation.py
- tests/tools/test_delegated_output_redaction.py
- tests/tools/test_execute_code_approval_cluster.py
- tests/tools/test_execute_code_local_session_approval.py
- tests/tools/test_local_env_vault_bootstrap_tokens.py
- tests/tools/test_request_tool_approval.py
- tests/tools/test_session_search_redaction.py
- tests/tools/test_skill_manage_exec_refusal.py
- tests/tools/test_skill_manager_neardup.py
- tests/tools/test_sudo_password_redaction.py
- tests/tools/test_terminal_error_redaction.py
- tests/tools/test_url_safety_authority_floor.py
- tests/tools/test_write_approval.py
- tests/tui_gateway/test_approval_cancelled_on_reap.py
- tests/tui_gateway/test_approval_expired_rule_save.py
- tests/tui_gateway/test_compute_host_routed_secret_hydration.py
- tests/tui_gateway/test_hosted_room_peer_approvals.py
- tests/tui_gateway/test_profiles_describe_secret_scope.py
- tests/tui_gateway/test_vault_methods.py
- tests/tui_gateway/test_vault_preview_fill.py
- tests/utils/test_url_safety.py
- tests/utils/test_url_safety_authority.py
- tests/utils/test_url_safety_managed.py
- tests/acp_adapter/test_gateway_editor_policy.py
- tests/acp_adapter/test_gateway_prompt_content.py
- tests/acp_adapter/test_session_mcp_config_servers.py
- tests/acp_adapter/test_session_mcp_frozen.py
- tests/agent/test_account_usage_fetch.py
- tests/agent/test_acp_client_invariants.py
- tests/agent/test_anthropic_bedrock_auth.py
- tests/agent/test_anthropic_token_scope_isolation.py
- tests/agent/test_astra_persistent_clock_replay.py
- tests/agent/test_auxiliary_explicit_cancellation.py
- tests/agent/test_auxiliary_provider_supplied_client.py
- tests/agent/test_azure_identity_adapter.py
- tests/agent/test_bedrock_adapter.py
- tests/agent/test_bedrock_mantle_session.py
- tests/agent/test_bedrock_request_timeout.py
- tests/agent/test_codex_app_server_event_bridge.py
- tests/agent/test_codex_app_server_integration.py
- tests/agent/test_command_token_source.py
- tests/agent/test_context_compressor.py
- tests/agent/test_copilot_acp_alias_compat.py
- tests/agent/test_credential_source_labels.py
- tests/agent/test_curator.py
- tests/agent/test_detached_worker_controls.py
- tests/agent/test_egress_bearer_ascii_edge.py
- tests/agent/test_failed_turn_notice_withheld.py
- tests/agent/test_file_safety_write_credentials.py
- tests/agent/test_ghost_skill_pruning.py
- tests/agent/test_gpt63_astra_persistent_mode.py
- tests/agent/test_i18n.py
- tests/agent/test_inline_edit_persistence.py
- tests/agent/test_interrupt_issuer_attribution.py
- tests/agent/test_launch_home_identity_cache.py
- tests/agent/test_manual_compression_feedback.py
- tests/agent/test_memory_provider.py
- tests/agent/test_memory_provider_caller_profile.py
- tests/agent/test_memory_provider_instance_claim.py
- tests/agent/test_moa_privacy_filter.py
- tests/agent/test_model_metadata_memo_keys.py
- tests/agent/test_multiplex_base_url_scope.py
- tests/agent/test_multiplex_cloud_credential_clients.py
- tests/agent/test_outbound_webhooks.py
- tests/agent/test_persistent_reasoning.py
- tests/agent/test_pre_compress_memory_context.py
- tests/agent/test_pre_compress_memory_context_handoff.py
- tests/agent/test_provider_media.py
- tests/agent/test_remote_fetch_ssrf_guard.py
- tests/agent/test_review_idle_queue.py
- tests/agent/test_run_agent_codex_responses.py
- tests/agent/test_run_agent_providers_streaming.py
- tests/agent/test_runtime_scope.py
- tests/agent/test_save_url_image.py
- tests/agent/test_serves_routed_profile_pin.py
- tests/agent/test_shell_hooks.py
- tests/agent/test_side_question_request.py
- tests/agent/test_suspend_expiry.py
- tests/agent/test_trace_upload.py
- tests/agent/test_vertex_adapter.py
- tests/agent/transports/test_codex_app_server_persistent.py
- tests/agent/transports/test_codex_app_server_session.py
- tests/bots/test_bot_failure_reasons.py
- tests/browser/test_browser_cleanup.py
- tests/context_engine/test_lcm_key_leak_followups.py
- tests/context_engine/test_lcm_region_mask.py
- tests/cron/test_cron_home_target_profile_scope.py
- tests/cron/test_cron_incidents.py
- tests/cron/test_cron_mcp_toolset_empty_block.py
- tests/cron/test_cron_multiplex_desktop_ticker_scope.py
- tests/cron/test_cron_multiplex_served_profile_parity.py
- tests/cron/test_cron_multiplex_terminal_hermes_home.py
- tests/cron/test_cron_no_agent.py
- tests/cron/test_cron_plugin_api.py
- tests/cron/test_cron_profile_isolation.py
- tests/cron/test_cron_prompt_injection.py
- tests/cron/test_cron_relay_run_forward.py
- tests/cron/test_cron_shared_scripts_and_stuck_page.py
- tests/cron/test_external_scheduler_multi_profile.py
- tests/cron/test_monitor_url_ssrf.py
- tests/cron/test_restart_safe_worker.py
- tests/cron/test_run_one_job.py
- tests/cron/test_script_claim_heartbeat.py
- tests/cron/test_shutdown_interrupt.py
- tests/cron/test_timezone.py
- tests/e2e/core/cli_tmux/test_classic_cli_live_session.py
- tests/e2e/core/security/test_store_traversal.py
- tests/gateway/relay/test_relay_discord_command_answer_authority.py
- tests/gateway/relay/test_relay_discord_press_authority.py
- tests/gateway/relay/test_relay_full_command_proof.py
- tests/gateway/relay/test_relay_registration.py
- tests/gateway/relay/test_self_provision.py
- tests/gateway/status_report/test_launch_only.py
- tests/gateway/status_report/test_reporter_schedule.py
- tests/gateway/test_abandoned_turn_prompt_withdrawal.py
- tests/gateway/test_access_policy_mixin.py
- tests/gateway/test_adapter_settings_profile_parity.py
- tests/gateway/test_adapter_settings_scoped_precedence.py
- tests/gateway/test_agent_cache_release_profile_scope.py
- tests/gateway/test_aiohttp_media_redirect_guard.py
- tests/gateway/test_api_server_response_store_profile_scope.py
- tests/gateway/test_api_server_runs_hosted_room.py
- tests/gateway/test_approve_deny_commands.py
- tests/gateway/test_bare_custom_launch_keeps_profile_route.py
- tests/gateway/test_base_auto_tts_profile_scope.py
- tests/gateway/test_builtin_platform_status.py
- tests/gateway/test_busy_followup_guard_release.py
- tests/gateway/test_busy_session_profile_scope.py
- tests/gateway/test_buzz_adapter.py
- tests/gateway/test_channel_overrides_profile_scope.py
- tests/gateway/test_choice_picker.py
- tests/gateway/test_completion_delivery.py
- tests/gateway/test_compress_command.py
- tests/gateway/test_config.py
- tests/gateway/test_control_socket_wake.py
- tests/gateway/test_cron_fire_multiplex_profile.py
- tests/gateway/test_detached_worker_launch.py
- tests/gateway/test_discord_config_allowlist_multiplex.py
- tests/gateway/test_discord_connect_username_access.py
- tests/gateway/test_gateway_delegation_mode.py
- tests/gateway/test_gateway_trust_env.py
- tests/gateway/test_google_chat.py
- tests/gateway/test_handoff_watcher_multiprofile.py
- tests/gateway/test_host_gateway_profile_env.py
- tests/gateway/test_housekeeping_profile_scope.py
- tests/gateway/test_image_batch_delivery_verdict.py
- tests/gateway/test_inbound_media_profile_scope.py
- tests/gateway/test_inbound_refs_profile_confined.py
- tests/gateway/test_irc_adapter.py
- tests/gateway/test_kanban_auto_decompose_board_scope.py
- tests/gateway/test_kanban_auto_subscribe_policy.py
- tests/gateway/test_kanban_finite_admission.py
- tests/gateway/test_kanban_multiplex_served_profile_parity.py
- tests/gateway/test_kanban_routed_transport.py
- tests/gateway/test_launch_profile_scope_fallback.py
- tests/gateway/test_left_core_platform_reload.py
- tests/gateway/test_local_closed_retirement.py
- tests/gateway/test_local_create_env_refs.py
- tests/gateway/test_local_desktop_identity.py
- tests/gateway/test_local_session_orphan_end.py
- tests/gateway/test_local_yolo_cold_restore.py
- tests/gateway/test_managed_turn_contract.py
- tests/gateway/test_managed_worker_env_boundary.py
- tests/gateway/test_managed_worker_profile_env.py
- tests/gateway/test_matrix.py
- tests/gateway/test_matrix_media_download_cap.py
- tests/gateway/test_matrix_mention.py
- tests/gateway/test_matrix_recovery_key_scope.py
- tests/gateway/test_mattermost.py
- tests/gateway/test_max_concurrent_sessions.py
- tests/gateway/test_media_download_retry.py
- tests/gateway/test_model_picker_persist.py
- tests/gateway/test_multiplex_credential_isolation.py
- tests/gateway/test_multiplex_endpoint_identity_scope.py
- tests/gateway/test_multiplex_interactive_auth.py
- tests/gateway/test_multiplex_pairing_stores.py
- tests/gateway/test_multiplex_primary_token_scope.py
- tests/gateway/test_multiplex_process_global_sinks.py
- tests/gateway/test_multiplex_process_memo_scope.py
- tests/gateway/test_multiplex_profile_authz.py
- tests/gateway/test_multiplex_residue_parity.py
- tests/gateway/test_multiplex_routing_authz.py
- tests/gateway/test_multiplex_secondary_connect_parallel.py
- tests/gateway/test_multiplex_secondary_port_binding_env.py
- tests/gateway/test_multiplex_served_profile_parity.py
- tests/gateway/test_multiplex_session_db_profile_scope.py
- tests/gateway/test_multiplex_shared_ingress.py
- tests/gateway/test_multiplex_yaml_env_bridge_isolation.py
- tests/gateway/test_native_config_owner_scope.py
- tests/gateway/test_native_warning_coverage.py
- tests/gateway/test_ntfy_plugin.py
- tests/gateway/test_outbound_image_download_cap.py
- tests/gateway/test_overview_command.py
- tests/gateway/test_pairing_allowlist_bypass.py
- tests/gateway/test_pending_voice_rehome_marker.py
- tests/gateway/test_platform_authz_scope.py
- tests/gateway/test_platform_hot_start.py
- tests/gateway/test_platform_reconcile_unmet_requirements.py
- tests/gateway/test_platform_session_model_picker.py
- tests/gateway/test_plugin_gateway_session_parity.py
- tests/gateway/test_plugin_origin_injection.py
- tests/gateway/test_process_completion_tail_snap.py
- tests/gateway/test_profile_scope_offloop.py
- tests/gateway/test_profile_scope_reentry_off_loop.py
- tests/gateway/test_profile_spool_recovery.py
- tests/gateway/test_prompt_restore_across_restart.py
- tests/gateway/test_proxy_mode.py
- tests/gateway/test_raft_adapter.py
- tests/gateway/test_reasoning_persistent.py
- tests/gateway/test_reasoning_persistent_run_sync.py
- tests/gateway/test_replace_ownership_guard.py
- tests/gateway/test_reply_context_model_boundary.py
- tests/gateway/test_reply_to_mode_config.py
- tests/gateway/test_reset_cleanup_profile_scope.py
- tests/gateway/test_restart_drain.py
- tests/gateway/test_restart_interrupt_intent_followups.py
- tests/gateway/test_rpc_scope_off_loop.py
- tests/gateway/test_run_progress_topics.py
- tests/gateway/test_secondary_ledger_profile_scope.py
- tests/gateway/test_session.py
- tests/gateway/test_session_bot_state.py
- tests/gateway/test_session_boundary_security_state.py
- tests/gateway/test_session_edit_policy.py
- tests/gateway/test_session_group_named_lender.py
- tests/gateway/test_session_kanban.py
- tests/gateway/test_session_kanban_run_off_loop.py
- tests/gateway/test_session_memory_review.py
- tests/gateway/test_session_oauth_override.py
- tests/gateway/test_session_plugin_rpc.py
- tests/gateway/test_session_prompt_hooks.py
- tests/gateway/test_session_prompt_hooks_scope.py
- tests/gateway/test_settled_result_size.py
- tests/gateway/test_shared_platform_boilerplate.py
- tests/gateway/test_shutdown_teardown_profile_scope.py
- tests/gateway/test_signal.py
- tests/gateway/test_simplex_files_folder.py
- tests/gateway/test_simplex_plugin.py
- tests/gateway/test_single_profile_flip_keeps_launch_work.py
- tests/gateway/test_single_profile_host_serves_new_profile.py
- tests/gateway/test_slack.py
- tests/gateway/test_slack_download_redirects.py
- tests/gateway/test_slack_download_ssrf.py
- tests/gateway/test_slash_access_dispatch.py
- tests/gateway/test_slash_config_writes_routed_profile.py
- tests/gateway/test_sms.py
- tests/gateway/test_standalone_gateway_launch_scope.py
- tests/gateway/test_standalone_injected_config.py
- tests/gateway/test_startup_launch_profile_hooks_scope.py
- tests/gateway/test_startup_warmup_profile_scope.py
- tests/gateway/test_systemd_scope_memory.py
- tests/gateway/test_teams.py
- tests/gateway/test_telegram_allow_from_groups_multiplex.py
- tests/gateway/test_telegram_media_flood.py
- tests/gateway/test_telegram_media_read_timeout.py
- tests/gateway/test_telegram_media_upload_retry.py
- tests/gateway/test_telegram_noise_filter.py
- tests/gateway/test_telegram_reactions.py
- tests/gateway/test_telegram_rich_messages.py
- tests/gateway/test_telegram_thread_fallback.py
- tests/gateway/test_user_device_computer_use.py
- tests/gateway/test_warning_notifications_transport.py
- tests/gateway/test_webhook_profile_egress.py
- tests/gateway/test_whatsapp_cloud.py
- tests/gateway/test_whatsapp_group_allowlist_env.py
- tests/gateway/test_yaml_env_bridge_retraction.py
- tests/gateway/test_yolo_command.py
- tests/gateway/test_yolo_launch_tristate.py
- tests/gateway/test_yolo_restart_revocation.py
- tests/hermes_cli/backup_keep_host/test_messaging.py
- tests/hermes_cli/test_anon_sign_in_flow.py
- tests/hermes_cli/test_apply_profile_override.py
- tests/hermes_cli/test_audio_router_scope.py
- tests/hermes_cli/test_audio_stream_native_ws.py
- tests/hermes_cli/test_audio_voice_live_routes.py
- tests/hermes_cli/test_auth_profile_fallback.py
- tests/hermes_cli/test_auth_provider_gate.py
- tests/hermes_cli/test_auth_provider_scope.py
- tests/hermes_cli/test_auth_registry_profile_rows.py
- tests/hermes_cli/test_auth_xai_grok_proxy.py
- tests/hermes_cli/test_auth_xai_http_credentials.py
- tests/hermes_cli/test_cli_yolo_resume_persistence.py
- tests/hermes_cli/test_cli_yolo_toggle.py
- tests/hermes_cli/test_codex_credential_host_binding.py
- tests/hermes_cli/test_codex_token_writethrough.py
- tests/hermes_cli/test_config.py
- tests/hermes_cli/test_config_declared_provider_credentials.py
- tests/hermes_cli/test_config_env_expansion.py
- tests/hermes_cli/test_config_env_ref_dotenv_ordering.py
- tests/hermes_cli/test_config_env_ref_served_profile.py
- tests/hermes_cli/test_credential_store_dirs.py
- tests/hermes_cli/test_cron_delivery_targets_scope.py
- tests/hermes_cli/test_cron_fire_dashboard.py
- tests/hermes_cli/test_custom_provider_identity.py
- tests/hermes_cli/test_custom_provider_key_env_scope.py
- tests/hermes_cli/test_dashboard_admin_endpoints.py
- tests/hermes_cli/test_data_dir_suffix.py
- tests/hermes_cli/test_debug.py
- tests/hermes_cli/test_deleted_profile_tombstone.py
- tests/hermes_cli/test_display_ws_sandbox_reach.py
- tests/hermes_cli/test_dotenv_parser.py
- tests/hermes_cli/test_env_loader.py
- tests/hermes_cli/test_fallback_config.py
- tests/hermes_cli/test_gateway_enroll_multiplex_warning.py
- tests/hermes_cli/test_gateway_migrate_backends_root_pin.py
- tests/hermes_cli/test_gateway_restart_watcher_host_profile_pin.py
- tests/hermes_cli/test_get_env_value_scope.py
- tests/hermes_cli/test_github_pr_preview.py
- tests/hermes_cli/test_guest_handoff.py
- tests/hermes_cli/test_history_commentary_display.py
- tests/hermes_cli/test_ignore_user_config_flags.py
- tests/hermes_cli/test_inventory_pricing.py
- tests/hermes_cli/test_kanban_db.py
- tests/hermes_cli/test_kanban_evidence_bundle.py
- tests/hermes_cli/test_kanban_gateway_restart_handoff.py
- tests/hermes_cli/test_kanban_linear_real_board.py
- tests/hermes_cli/test_kanban_linear_transport.py
- tests/hermes_cli/test_kanban_pre_pr_verifier.py
- tests/hermes_cli/test_kanban_wake_gate.py
- tests/hermes_cli/test_kanban_worker_model_preflight.py
- tests/hermes_cli/test_kanban_worker_spawn_toolsets.py
- tests/hermes_cli/test_left_core_dingtalk.py
- tests/hermes_cli/test_left_core_provider_rows.py
- tests/hermes_cli/test_left_core_weixin.py
- tests/hermes_cli/test_left_core_yuanbao.py
- tests/hermes_cli/test_linear_issue_preview.py
- tests/hermes_cli/test_logs.py
- tests/hermes_cli/test_malloc_arena_cap.py
- tests/hermes_cli/test_managed_scope_test_context.py
- tests/hermes_cli/test_marked_home_env_values.py
- tests/hermes_cli/test_marked_home_host_commands.py
- tests/hermes_cli/test_model_catalog.py
- tests/hermes_cli/test_model_options_session_usage.py
- tests/hermes_cli/test_model_probe_credentials.py
- tests/hermes_cli/test_model_setup_public.py
- tests/hermes_cli/test_model_switch_custom_providers.py
- tests/hermes_cli/test_multiplex_cli_cache_scope.py
- tests/hermes_cli/test_nous_auth_keepalive.py
- tests/hermes_cli/test_nous_nonproduction_inference_host.py
- tests/hermes_cli/test_picker_key_cmd_discovery.py
- tests/hermes_cli/test_plugin_api_consent_gate.py
- tests/hermes_cli/test_plugin_home_moved.py
- tests/hermes_cli/test_plugin_host_launcher.py
- tests/hermes_cli/test_plugin_host_linked_homes.py
- tests/hermes_cli/test_plugin_media.py
- tests/hermes_cli/test_plugin_message_injection.py
- tests/hermes_cli/test_plugin_native_ws_scope.py
- tests/hermes_cli/test_plugin_storage_contracts.py
- tests/hermes_cli/test_plugin_validate_private_imports.py
- tests/hermes_cli/test_plugins.py
- tests/hermes_cli/test_profile_delete_held_lock.py
- tests/hermes_cli/test_profile_delete_service_name.py
- tests/hermes_cli/test_profile_describer.py
- tests/hermes_cli/test_profile_display_name.py
- tests/hermes_cli/test_profile_distribution.py
- tests/hermes_cli/test_profile_distribution_preflight.py
- tests/hermes_cli/test_profile_distribution_swap.py
- tests/hermes_cli/test_profile_export_credentials.py
- tests/hermes_cli/test_profile_identity_purge_cmd.py
- tests/hermes_cli/test_profile_provision.py
- tests/hermes_cli/test_profile_publication_after_delete.py
- tests/hermes_cli/test_profile_rename_checkpoints.py
- tests/hermes_cli/test_profile_rename_kanban_boards.py
- tests/hermes_cli/test_profile_rename_service.py
- tests/hermes_cli/test_profile_shared_consent.py
- tests/hermes_cli/test_profiles.py
- tests/hermes_cli/test_profiles_backfill_channels.py
- tests/hermes_cli/test_profiles_clone_host_managed.py
- tests/hermes_cli/test_profiles_memory_hooks.py
- tests/hermes_cli/test_profiles_run_elsewhere.py
- tests/hermes_cli/test_prompt_api_key.py
- tests/hermes_cli/test_provider_base_url_env_scope.py
- tests/hermes_cli/test_proxy_auth_gate.py
- tests/hermes_cli/test_quick_commands.py
- tests/hermes_cli/test_relay_plugin_migrate.py
- tests/hermes_cli/test_runtime_provider_missing_profile_key.py
- tests/hermes_cli/test_sandbox_image_switch.py
- tests/hermes_cli/test_sdk_fetch.py
- tests/hermes_cli/test_sdk_host_hardening.py
- tests/hermes_cli/test_sdk_jonny_gateway_http_misc.py
- tests/hermes_cli/test_sdk_manifest.py
- tests/hermes_cli/test_sdk_profile_services.py
- tests/hermes_cli/test_sdk_surface.py
- tests/hermes_cli/test_ssh_workspace_fs.py
- tests/hermes_cli/test_update_channel_root_scope.py
- tests/hermes_cli/test_update_state_compat.py
- tests/hermes_cli/test_web_delegation_routing.py
- tests/hermes_cli/test_web_host_terminal_persistence.py
- tests/hermes_cli/test_web_messaging_platform_profile_scope.py
- tests/hermes_cli/test_web_multi_profile_scope.py
- tests/hermes_cli/test_web_profile_delete_settlement.py
- tests/hermes_cli/test_web_profile_describe_scope.py
- tests/hermes_cli/test_web_profile_export_download.py
- tests/hermes_cli/test_web_profiles_model_scope.py
- tests/hermes_cli/test_web_routers_destructive_profile_scope.py
- tests/hermes_cli/test_web_server.py
- tests/hermes_cli/test_web_server_fs.py
- tests/hermes_cli/test_web_server_idle_proof.py
- tests/hermes_cli/test_web_server_launch_env_freeze.py
- tests/hermes_cli/test_web_server_messaging_profiles.py
- tests/hermes_cli/test_web_server_profile_unification.py
- tests/hermes_cli/test_web_terminal_backend_profile_scope.py
- tests/hermes_cli/test_web_toolset_profile_scope.py
- tests/hermes_cli/test_webapp_auth_cli.py
- tests/hermes_cli/test_webapp_socket_profile_scope.py
- tests/hermes_cli/test_welcome_trial.py
- tests/hermes_cli/test_worker_first_always_grant.py
- tests/hermes_cli/test_xiaomi_provider.py
- tests/hermes_cli/test_yolo_startup_order.py
- tests/plugins/config_backends/test_remote_backend_lock_order.py
- tests/plugins/config_backends/test_remote_credential_scope.py
- tests/plugins/config_backends/test_remote_nous_cold_boot.py
- tests/plugins/image_gen/test_meta_ai_provider.py
- tests/plugins/image_gen/test_openai_codex_provider.py
- tests/plugins/memory/test_refused_provider_tool_dispatch.py
- tests/plugins/model_providers/test_opencode_go_profile.py
- tests/plugins/platforms/buzz/test_buzz_unscoped_requirement_gate.py
- tests/plugins/platforms/matrix/test_multi_member_dm_shared.py
- tests/plugins/platforms/photon/test_multiplex_profile_scope.py
- tests/plugins/platforms/test_discord_gate_isolation.py
- tests/plugins/platforms/test_discord_reauthorize_allowed_roles.py
- tests/plugins/platforms/test_live_allowlist_edits.py
- tests/plugins/platforms/test_live_allowlist_host_profile.py
- tests/plugins/test_a2a_plugin.py
- tests/plugins/test_a2a_startup_tokens.py
- tests/plugins/test_chronos_cron.py
- tests/plugins/test_kanban_dashboard_plugin.py
- tests/plugins/test_multiplex_plugin_cache_scope.py
- tests/plugins/video_gen/test_deepinfra_provider.py
- tests/plugins/video_gen/test_openrouter.py
- tests/scripts/test_check_packaged_imports.py
- tests/scripts/test_check_plugin_sdk_usage.py
- tests/scripts/test_code_health_profile_setter_rule.py
- tests/scripts/test_code_health_utils_import_rule.py
- tests/speech/test_audio_container.py
- tests/speech/test_tts_lease_owner.py
- tests/speech/test_tts_lifecycle_leases.py
- tests/speech/test_tts_streaming.py
- tests/terminal_backends/test_docker_environment.py
- tests/terminal_backends/test_local_env_multiplex_scope.py
- tests/terminal_backends/test_process_registry_env_poller.py
- tests/terminal_backends/test_profile_gate_env_shape.py
- tests/terminal_backends/test_routed_home_identity.py
- tests/terminal_backends/test_ssh_environment.py
- tests/terminal_backends/test_sync_back_gc_stall.py
- tests/terminal_backends/test_vercel_sandbox_profile_credentials.py
- tests/tools/builtin/files/test_guards.py
- tests/tools/mcp/test_mcp_multiplex_and_isolation.py
- tests/tools/mcp/test_mcp_trust_and_capabilities.py
- tests/tools/test_approved_command_clean_slate.py
- tests/tools/test_blocked_command_guidance.py
- tests/tools/test_bot_relay.py
- tests/tools/test_browser_camofox_auth.py
- tests/tools/test_browser_camofox_persistence.py
- tests/tools/test_browser_console.py
- tests/tools/test_browser_eval_ssrf.py
- tests/tools/test_browser_hardening.py
- tests/tools/test_browser_profile_scope_edges.py
- tests/tools/test_browser_ssrf_local.py
- tests/tools/test_browser_use_cli.py
- tests/tools/test_builtin_browser_cleanup.py
- tests/tools/test_check_fn_probe_timeout.py
- tests/tools/test_clawhub_owner_http.py
- tests/tools/test_clawhub_zip_stream.py
- tests/tools/test_code_execution.py
- tests/tools/test_code_kernel.py
- tests/tools/test_code_kernel_remote.py
- tests/tools/test_completed_process_results.py
- tests/tools/test_computer_use_cua_0_10_permissions.py
- tests/tools/test_computer_use_delivery_ladder.py
- tests/tools/test_delegate_restart_recovery.py
- tests/tools/test_delegation_profile_route.py
- tests/tools/test_discord_tool.py
- tests/tools/test_docker_session_isolation.py
- tests/tools/test_env_passthrough.py
- tests/tools/test_env_teardown_profile_scope.py
- tests/tools/test_fal_direct_profile_key.py
- tests/tools/test_forget_rules_cron_and_policy.py
- tests/tools/test_hardline_escaped_quote_state.py
- tests/tools/test_hosted_host_disclosure.py
- tests/tools/test_kanban_tools.py
- tests/tools/test_local_env_blocklist.py
- tests/tools/test_local_env_plugin_strip.py
- tests/tools/test_managed_browserbase_and_modal.py
- tests/tools/test_managed_scope_network_settings.py
- tests/tools/test_managed_scope_private_url_pin.py
- tests/tools/test_managed_scope_tool_policy.py
- tests/tools/test_memory_patch_action.py
- tests/tools/test_memory_target_contract.py
- tests/tools/test_memory_tool.py
- tests/tools/test_modal_profile_client.py
- tests/tools/test_modal_sandbox_fixes.py
- tests/tools/test_multiplex_tool_cache_scope.py
- tests/tools/test_multiplex_tool_credential_scope.py
- tests/tools/test_process_registry.py
- tests/tools/test_session_search_profile_scope.py
- tests/tools/test_skill_background_review_scan.py
- tests/tools/test_skill_bundle_provenance.py
- tests/tools/test_skill_manage_batch.py
- tests/tools/test_skill_pending_diff_batch.py
- tests/tools/test_skills_hub_github_fetch.py
- tests/tools/test_skills_hub_redirect_guard.py
- tests/tools/test_skills_tool.py
- tests/tools/test_stage2_hook_nous_routing_env.py
- tests/tools/test_terminal_output_transform_hook.py
- tests/tools/test_terminal_scope_multiplex.py
- tests/tools/test_terminal_self_repo_guard.py
- tests/tools/test_terminal_task_cwd.py
- tests/tools/test_terminal_tool_requirements.py
- tests/tools/test_terminal_trailing_amp_auto_background.py
- tests/tools/test_threat_patterns_forget.py
- tests/tools/test_tool_backend_helpers.py
- tests/tools/test_tts_command_providers.py
- tests/tools/test_user_device_machines.py
- tests/tools/test_vision_tools.py
- tests/tools/test_voice_credential_pool_resolution.py
- tests/tools/test_web_extract_cache_final_url.py
- tests/tools/test_web_extract_redirect_gate.py
- tests/tools/test_web_free_fast_search.py
- tests/tools/test_web_tools_config.py
- tests/tui_gateway/test_background_thread_profile_scope.py
- tests/tui_gateway/test_billing_profile_scope.py
- tests/tui_gateway/test_cross_process_orphan_ownership.py
- tests/tui_gateway/test_eager_multiplex_activation.py
- tests/tui_gateway/test_fd_listener_owner.py
- tests/tui_gateway/test_interrupt_agent_loop_stopped_hook.py
- tests/tui_gateway/test_launch_home_isolation.py
- tests/tui_gateway/test_launch_profile_scope_plugin_hooks.py
- tests/tui_gateway/test_legacy_fallback_launch_explicit_profile.py
- tests/tui_gateway/test_multi_profile_hosting_fail_closed.py
- tests/tui_gateway/test_multi_profile_hosting_transitions.py
- tests/tui_gateway/test_plugin_command_profile_scope.py
- tests/tui_gateway/test_profile_config_scope.py
- tests/tui_gateway/test_profile_terminal_scope_entrypoints.py
- tests/tui_gateway/test_protocol.py
- tests/tui_gateway/test_resume_session_yolo.py
- tests/tui_gateway/test_retirement_workers.py
- tests/tui_gateway/test_served_profile_child_env.py
- tests/tui_gateway/test_served_profile_child_env_authority.py
- tests/tui_gateway/test_session_cwd_profile_key.py
- tests/tui_gateway/test_session_usage_profile_scope.py
- tests/tui_gateway/test_shell_exec_security.py
- tests/tui_gateway/test_subagent_roster_profiles.py
- tests/tui_gateway/test_sudo_command_context.py
- tests/tui_gateway/test_tools_readback_scope.py
- tests/tui_gateway/test_tui_gateway_server.py
- tests/tui_gateway/test_tui_gateway_server_attachments.py
- tests/tui_gateway/test_tui_gateway_server_config_and_slash.py
- tests/tui_gateway/test_tui_gateway_server_dispatch_and_redirect.py
- tests/tui_gateway/test_tui_gateway_server_profile_sessions.py
- tests/tui_gateway/test_tui_gateway_server_prompt_submit.py
- tests/tui_gateway/test_turn_finished_failure_cause.py
- tests/tui_gateway/test_turn_tts_profile_context.py
- tests/tui_gateway/test_undo_command.py
- tests/utils/test_url_syntax_error.py
