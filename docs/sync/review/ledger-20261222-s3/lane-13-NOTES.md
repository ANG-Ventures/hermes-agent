# Lane 13 (approval), t_e194a722: work in progress, host went down

NOT final. The commit is not buildable alone. Prepass tip 8bab25f6073c, conflict fingerprint cfc9b604 matched.
Final branch must be parity/s3/lane-13: ONE commit on 3307790714c3 with lane-13.md and lane-13.json (neither is written yet).

## Files done (all 14 lane files have a resolution, no conflict markers)
- Upstream stubs byte for byte: tools/approval.py, tools/write_approval.py, tools/url_safety.py, tools/self_repo_guard.py. Deleted: tools/shell_heredoc.py, tools/threat_patterns.py.
- approval/gate.py: upstream byte for byte. Fork `_gate_bypassed` and `_get_approval_mode` are dropped on purpose: upstream `_bypass_honoured` covers yolo, unattended -z and mode=off for every gate. Guard: tests/tools/test_approval_mode_off_bypass.py (rewritten, 3 passed).
- approval/detection/shell_heredoc.py: `_inert_heredoc_ranges` (replaces upstream `_inert_heredoc_body_ranges`, no other caller), `inert_python_heredoc_bodies`, `python_semicolon_chain`.
- approval/detection/patterns.py: fork heredoc masking before the hardline scan; HERMES_ALLOW_REBOOT downgrade, also in `_hardline_fallback`; the dangerous rows are derived from HARDLINE_PATTERNS so they keep upstream's `sudo -l` exclusion.
- approval/threat_patterns.py (cat word boundary), approval/write_approval.py (`_create_preview`, `_DELETED`), utils/url_safety.py (persist names, `sensitive_query_param_name`, parse_qsl import), approval/detection/self_repo_guard.py (hint_value quoting, `_scratch_dir_hint`), agent/command_token_source.py (utf-8), agent/secret_scope.py (upstream), hermes_cli/profile_env.py (HERMES_KANBAN_BOARD removed from the exact set, fork #2241; the HERMES_KANBAN_ prefix still matches it).
- agent/redact_vault_values.py: fork registry (credential slots, served and op-cache values, JSON guard); `vault_values` now includes configured credentials.
- agent/redact.py: fork keyword `keep_phones` became upstream's `keep_phone_numbers`. The JSON guard sits in redact_sensitive_text, not redact_credential_shapes (git had merged it there with an undefined `raw`). ENV exemptions are shared with redact_code_output.
- Extra edits nobody owns: agent/persistent_reasoning.py (`_SECRET_SCOPE` is gone; the old import failed closed and counted every profile as routed), tools/web_pdf_local.py, and the test files in this commit.

## Left
1. agent/redact.py, cut-off PEM keys (`_PEM_CUT_BODY`, `_redact_private_key_blocks`): UNFINISHED, 7 tests red.
   Now: full block, then upstream's partial pass, then the fork cut pass. Red: 3 in tests/agent/test_redact_truncated_secrets.py (a short unpadded last body line stays visible, because the partial pass already consumed the BEGIN line) and 4 in tests/secret_sources/test_applied_secret_redaction.py (`BEGIN` + `note` must stay visible, the fork cut pass masks it).
   The earlier order (fork regex first, then partial) passed all of test_redact_truncated_secrets.py and failed 5 in test_applied_secret_redaction.py.
   Idea, not tried: run the fork cut pass BEFORE the partial pass, but only when the body has at least one line of 16+ base64 chars that is not all hex, or an escaped newline / Proc-Type header.
   tests/agent/test_redact.py passed 313 before this last edit; the re-run after it was cut off by a timeout.
2. tests/agent/test_redact_structured.py: 2 cases expect redact_sensitive_text to corrupt JSON; the fork guard keeps it valid, so the premise looks stale. Not edited yet.
3. Finish the test run. Per-file results so far are below; they predate the PEM edit. Files not listed did not run. To run: the test files naming the lane's modules (tests/approval/* first, then the rest).
4. Write lane-13.md and lane-13.json, paste the pre-push checks, push the final branch.

## Follow-ups for other lanes
- FOLLOWUP: agent/memory_manager.py (lane 22): call redact_for_egress with keep_phone_numbers=True, not keep_phones=True (TypeError otherwise); keep upstream's urls argument.
- FOLLOWUP: tools/browser_tool.py (lane 17): import redact_cdp_url from agent.redaction.cdp_path; tools.url_safety becomes utils.url_safety.
- FOLLOWUP: agent/home_deletion_guard.py line 801 (lane 50) and cron/lifecycle_guard.py (lane 19): tools.shell_heredoc becomes approval.detection.shell_heredoc. Lane 19 must keep `_mask_python_data_strings` and `_writes_then_runs`: approval/detection/patterns.py imports both.
- FOLLOWUP: tools/async_delegation_store.py (no lane) lines 1211 and 1229: tools.url_safety becomes utils.url_safety (goes through the stub today).
- FOLLOWUP: agent/trajectory.py:52 and tools/mcp/policy.py:126 call redact_sensitive_text(json.dumps(...)); the fork test test_redact_json_leaf.py forbids it. Owners not looked up.
- Registry row 4 (cron-subagent approval gate): lifecycle absorbed, gate.py is upstream's; tests/tools/test_cron_subagent_session.py not run yet.

## Reds seen so far that look like other lanes (scaffold has upstream's side)
- lane 45: mask_cards_for_tool missing from agent/tool_dispatch_helpers.py. lane 21: kanban_db `_home_session_guarded`, `_worker_processes` (test_kanban_redaction.py: 12 setup errors, so its merged tests are unproven).
- Seen, not traced to a lane: `_SUMMARY_REFUSALS`, `provider_routing_agent_kwargs`, `_job_script_kwargs`, `_memory_prefetch`, VaultItemMeta `category`, test_cron_jobs_error_redaction (2), test_redact_served_replies_logs (13), test_browser_vault_plugin_isolation (10 errors), test_code_execution_output_redaction (2, KeyError 'output').
- For test_guard_judges_target.py and test_lifecycle_guard_heredoc_data.py the scaffold's cron/lifecycle_guard.py was the FORK's file with imports repointed, a stand-in for lane 19's result.

## Test results (exit code, file, summary)
