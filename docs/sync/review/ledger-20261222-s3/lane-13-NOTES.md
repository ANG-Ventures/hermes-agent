# Lane 13 (approval), t_e194a722: work in progress, PARKED by the operator (run 2, msa2-1, 2026-12-23)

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

## Run 2 (msa2-1): what changed since run 1
- The run 1 files were lost with ci-box. They were rebuilt by replaying run 1's edit commands from its transcript, on a fresh staged merge (fingerprint cfc9b604 matched).
- Cut-off PEM keys: DONE. The fork cut pass (`_PRIVATE_KEY_CUT_RE`) runs before upstream's partial pass. A body line is 16+ base64 characters that are not all hex, or a short line with mixed case inside (`Zm9vYm`); one padded trailer is allowed. `note`, `done`, `0` after a header or key stay visible (upstream's rule).
  Residual risk: a cut last line of plain lower-case letters or digits stays visible (at most 15 characters). The fork masked it before; upstream's tests forbid that.
- tests/tools/test_skill_manage_exec_refusal.py and tests/tools/test_skill_manager_neardup.py are NOT in this lane any more: lane 22's wip has the same repoint plus its own change. If lane 22's final manifest lacks them, repoint tools.write_approval to approval.write_approval there.

## Left
1. tests/agent/test_redact_structured.py (upstream-only file, no lane owns it): test_secret_is_removed_when_whole_document_redaction_corrupts_json, 2 cases, expects redact_sensitive_text to corrupt JSON. The fork's JSON guard (`_json_structural_guard`) keeps it valid, so the premise is stale. Edit the test (assert the output parses and the raw secret is gone), and list it in extra_edits.
2. The test run over the merged tree: NOT DONE in run 2, only the four files below. Plan: this lane's own test files first, then every test file naming the lane's modules, one at a time.
3. Write lane-13.md and lane-13.json, delete this NOTES file from the final commit, paste the pre-push checks, push parity/s3/lane-13 as ONE commit on 3307790714c3.

## How to resume
Helper scripts are attached to the card as lane13-tools.tar.gz. Stage the merge as the brief says, copy this branch's files in, delete the two tools/ files, run scaffold.sh 13, fetch the wip branches to refs/remotes/w/NN, then overlay.py 19 21 22 26. With those four overlaid, plus the fork's provider_routing_agent_kwargs appended to gateway/run_config_loaders.py as a stand-in (lane 32), gateway.run, run_agent, cli, cron.scheduler, tui_gateway.server and kanban_db all import. Overlaying every wip branch does not import.

## Tests run in run 2 (after the PEM edit)
- tests/secret_sources/test_applied_secret_redaction.py: 13 passed
- tests/agent/test_redact_truncated_secrets.py: 13 passed
- tests/agent/test_redact.py: 313 passed
- tests/agent/test_redact_structured.py: 2 failed, 36 passed (item 1)
Run 1's per-file results predate the PEM edit and their logs are gone; treat those files as not run.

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
