# Lane 01 (unbundled): ledger, parity slice 2 (upstream v0.23.0)

Card t_64decda2. Ours 387f58d33da3, theirs 2bd378ed1b8d, base 818c13be1dc4. Conflict fingerprint reproduced
(24cfa78d..., git 2.53.0, default config). 40 files: 28 merged, 12 deleted. Lint normalising (R4) was not used on
any file; every hunk was resolved by hand from the diff3 view.

## Files

Deleted (R3, brief notes):

- hermes_cli/copilot_auth.py: deleted. `gh_is_shim_fronted` (#1308) moved unchanged to the new hermes_cli/gh_shim.py; both core importers repointed. `_probe_gh_cli_token`'s shim skip goes with the Copilot probe. Risk: three lane 10/20 files still import the deleted module, see FOLLOWUP.
- mcp_serve.py: deleted (plugin-catalog/mcp-serve.yaml). Dropped fork delta, a fix to offer the plugin: `EventBridge._poll_once` records the state.db mtime AFTER the index load, so opening SessionDB does not re-trigger the next poll.
- optional-skills/mlops/training/trl-fine-tuning/templates/basic_grpo_training.py: deleted; fork delta was a docstring underline.
- plugins/model-providers/solstice/__init__.py, auth.py, transport.py: stay deleted (ruling 15).
- plugins/observability/langfuse/__init__.py: deleted (plugin-catalog/langfuse.yaml). Dropped fork delta, a fix to offer the plugin (#797): unmeasured usage terms are omitted from `usage_details`, no partial cost is exported, and `metadata.usage_unknown` names them (`_unknown_usage_details`, `_unknown_flags_namespace`, `_canonical_usage_and_cost`, `_usage_and_cost`, `on_post_llm_call`).
- tests/hermes_cli/test_copilot_auth.py: deleted. The gh-shim cases live in tests/hermes_cli/test_gh_shim.py. The two cases that drove the Copilot probe are replaced by `test_git_credentials_skip_a_shim_and_run_a_real_gh`; the env-token case had only the Copilot resolver as subject and is gone.
- tests/plugins/test_langfuse_plugin.py, tests/test_mcp_serve.py: deleted with their subjects.
- tools/apply_layout_tool.py: deleted; set_theme replaces it. The fork description lint scans every registered tool, so it covers set_theme, and set_theme's text says "Hermes": FOLLOWUP.
- tools/start_chat_tool.py: deleted; one leftover name in lane 20: FOLLOWUP.

Merged:

- acp_adapter/entry.py: upstream (the ACP process is a viewer; the gateway ends sessions), plus the fork's join of title threads at exit (t_af257407), now only when agent.title_generator is loaded. Risk: none seen.
- acp_adapter/server.py: upstream; both sides made the same change (cancel ends the turn only).
- agent/tool_dispatch_helpers.py: fork's three multimodal functions kept, upstream's signature on the next one.
- agent/tool_guardrails.py: fork's `unattended` argument kept, upstream's return annotation.
- agent/verify/runner.py: both (fork utf-8 decoding, upstream `check=False`).
- hermes_cli/observability/schemas/hermes.shared_metrics.v4.schema.json: union (messaging, moa, onboarding). The tool_name enum lacks seven fork tools; the fork's copy lacked them too, not changed here.
- hermes_cli/tools_config.py: upstream comment, fork default-off names kept (moa, file_read, skills_read). See OPERATOR-DECISION 1.
- plugins/context_engine/__init__.py, plugins/memory/__init__.py: fork load lock wrappers kept, upstream annotations.
- tests/acp_adapter/test_acp_mcp_discovery.py: fork (ordering witness instead of a stopwatch); upstream only reformatted the replaced assert.
- tests/agent/lsp/test_client_e2e.py: upstream; same race fix as the fork's.
- tests/agent/test_verification_stop_caching.py: fork; its context manager replaces upstream's reload helper.
- tests/fixtures/resolution_allowlist.json: skills_hub_github row kept (still a bare which); terminal_tool_backends row dropped (no which() left on either surviving side).
- tests/hermes_cli/test_catalog_json.py: upstream; it reads the sentinel from the module, so it holds whichever sentinel lane 10 keeps.
- tests/plugins/image_gen/test_openrouter_compat_provider.py: upstream; same fix as the fork's.
- tools/AGENTS.md: fork text (detached units, admission, /stop leaves background units running, t_8c4608e6) plus upstream's longer list of turn stops. Upstream's rule that gateway /stop ends background units is NOT taken; see FOLLOWUP.
- tools/close_terminal_tool.py, tools/focus_pane_tool.py: upstream's shorter text; it already has no brand name.
- tools/read_window_tool.py, tools/tour_tool.py: upstream's text with the fork's brand-neutral wording.
- toolsets.py: fork core list kept in full; `browser_exec` and upstream's `browser_vault` are in no toolset (R1). browser_exec registers under its own "browser-use" toolset, so naming that toolset still offers it. The `browser` toolset keeps the fork's description. Lane 02: this is the text to build on.
- agent/copilot_acp_client.py: upstream's deprecated alias. The fork's refusal marker names are served through it.
- agent/lsp/eventlog.py: fork `log_host_cap_reached` kept, added to upstream's sorted `__all__`.
- agent/lsp/manager.py: upstream split the broken-server cleanup into `_detach_broken` plus a tool-thread and a loop-side caller. `_detach_broken` now also returns the host slot, and BOTH callers release it after the shutdown attempt. Taking upstream's side would have leaked one host slot per broken server.
- plugins/video_gen/fal/__init__.py: fork `coerced` report kept in upstream's shape.
- agent/verification_evidence.py: upstream's `_segment_status` / `_normalize_tokens` replace `_exit_status_is_attributable` and the fork's `./` strip (same behaviour). Fork `_effective_cwd` and the `env -i -u` prefix kept. SILENT DEFECT fixed: upstream's `record_terminal_result` no longer goes through `classify_verification_command`, so the fork's leading `cd <repo> &&` rule had stopped applying to recorded runs; it is applied there now.
- model_tools.py: fork `handle_function_call` relabel wrapper, `substage` timing and scope-block hook kept; the hook now gets upstream's `scope_block_reason`. Unused `file_signature` import dropped. SILENT DEFECT fixed: git had removed, with no conflict, the schema notes and the legacy `browser_tools` name for the fork's browser_* tools; restored next to upstream's (`_rewrite_browser_navigate`, vault notes for browser_type / browser_vault_list / browser_vault_fill).
- tools/registry.py: union: `strict_args`, `extra_accepted_args`, `execution_timeout`. Upstream's removal of `_BROWSER_IDENTITY_KEYS` accepted; it served the deleted browser-extension broker.

Extra edits:

- agent/acp_client.py: fork refusal marker carried from `CopilotACPClient._run_prompt` to `ACPClient._run_prompt`, so it now covers every ACP provider.
- hermes_cli/git_credentials.py, tools/skills_hub_github.py: import repointed to hermes_cli/gh_shim.py. Read once in full diff against ours: the rest is upstream's (raw-host download, new taps, `check=False`).
- tests/agent/test_usage_unknown_null_container_exports.py, tests/agent/test_usage_unknown_persisted_export.py: Langfuse cases removed, SessionDB / CLI / TUI cases kept.
- hermes_cli/gh_shim.py, tests/hermes_cli/test_gh_shim.py: new.

## Registry features

- row 7, messaging + moa toolsets present: survived. toolsets.py "messaging" and "moa" entries, with the fork comment block above them; hermes_cli/tools_config.py lists both as configurable and keeps moa default-off; both names are in the shared-metrics schema. Fork-only names checked at runtime in the core list: skill_search, browser_lease_release, mem0_remember, session_model, kanban_attachment_read.

## FOLLOWUP

- FOLLOWUP: agent/client_lifecycle.py (lane 20) needs its two `hermes_cli.copilot_auth` imports gone (`_apply_copilot_token`, `_try_refresh_copilot_client_credentials`).
- FOLLOWUP: hermes_cli/model_setup_flows.py and hermes_cli/models.py (lane 10) need their `hermes_cli.copilot_auth` imports gone (3 sites).
- FOLLOWUP: agent/agent_runtime_helpers.py line 105 (lane 20) still names the deleted `setup_choose` tool. Registry row 77 names no deleted path.
- FOLLOWUP: tools/browser_use_cli.py and the fork browser modules (lane 02): `browser.backend` unset means Browser Use mode whenever browser-harness is importable, and that mode hides the fork's browser_* tools. With browser_exec in no toolset, such a profile would have NO browser. No Studio config sets `browser.backend` (read 2026-12-22). The browser_* tools must stay offered unless the backend is set to browser-use on purpose.
- FOLLOWUP: tests/fixtures/resolution_allowlist.json (this lane's file): if lane 02 restores fork browser modules that hold a bare which() (`_chromium_installed`, `_find_agent_browser`), the assembler adds one row per site; upstream removed those rows.
- FOLLOWUP: tools/set_theme_tool.py needs "the Hermes desktop app" changed to "the desktop app" in its description (fork brand lint, tests/tools/test_tool_description_brand_leak.py). The manage_catalog tool's description ("Find and install Hermes catalog plugins") needs the same.
- FOLLOWUP: the fork tools session_model and skill_search need a shorter first sentence: upstream's test_builtin_catalog_lines_are_whole_first_sentences flags both as clipped.
- FOLLOWUP: gateway stop paths (lanes 03, 04, 11): keep the fork rule that /stop leaves background units running (t_8c4608e6); upstream's /stop ends them.
- FOLLOWUP: tests/fixtures/prompt_surface/** pins upstream's tool surface with browser_exec; regenerate or re-pin at assembly.
- FOLLOWUP: hermes_cli/github_api.py `_gh_cli_token` runs `gh auth token` without the gh-shim check. It did so before this slice too.
- FOLLOWUP: docs/sync/fork-features.json has no row for the gh-shim check, the ACP refusal marker or the LSP host cap.

## OPERATOR-DECISION

- OPERATOR-DECISION 1: `hermes tools` browser picker. Upstream's rows (taken) set up Chromium for browser_exec and drop the Camofox and Browser Use rows; the hook that installed the agent-browser CLI, which the fork's browser_* tools need, is gone from hermes_cli/tools_config_post_setup.py. Existing hosts are unaffected. A NEW host would need agent-browser installed another way, or the row and hook restored.

## Checks

Static, on the staged merge:

- Conflict markers (all four tokens): 0 in all 35 files. Python compiles, both JSON files parse, no duplicated function or class name inside a file, ruff F821/F811 clean. Upstream's ruff config leaves 3 notes, all on lines the fork already had.
- Name comparison against both sides. Missing names, all explained above: hermes_cli/tools_config.py `_LANGFUSE_PUBLIC`, `_LANGFUSE_SECRET` (left with Langfuse); agent/verification_evidence.py `_exit_status_is_attributable` (replaced); tools/registry.py `_BROWSER_IDENTITY_KEYS`; tests/agent/test_verification_stop_caching.py upstream's `_restore_modules`, `_restore_sys_modules`; model_tools.py `handle_function_call._emit` is now `_handle_function_call._emit`; agent/copilot_acp_client.py: 46 former names, 44 served by upstream's `__getattr__` and the 2 refusal names forwarded by this lane; the removed Langfuse tests.
- Every line only one side had added was listed against the result; each one missing is a hunk described above.
- Kept-name counts: registry.py strict_args 4, extra_accepted_args 4, execution_timeout 3 (field, parameter, constructor call); model_tools.py one `substage` import, one `scope_block_reason`, one `on_scope_block` call; verification_evidence.py `_effective_cwd` defined once, called twice; acp_client.py marker defined once, called once.
- Clean-merged files read: agent/acp_client.py (whole), hermes_cli/git_credentials.py and tools/skills_hub_github.py (diff against ours).
- No default value changed in this lane's files (R6).

Tests. The staged tree cannot be imported (283 source files of other lanes hold markers), so single test files ran in a scratch copy of upstream v0.23.0 with this lane's files and the fork-only modules laid over it. That is NOT the assembled tree. Python 3.14.

- Passed: tests/hermes_cli/test_gh_shim.py (5); test_acp_refusal_marker, test_acp_client, test_acp_client_invariants, test_copilot_acp_alias_compat, test_acp_openai_bridge (58 together); tests/agent/test_verification_evidence.py (80); tests/agent/test_verification_stop_caching.py (3); tests/hermes_cli/test_relay_shared_metrics.py (102); tests/acp_adapter/test_title_thread_shutdown.py, test_gateway_entry_lifecycle.py, test_acp_mcp_discovery.py, test_catalog_json.py, test_openrouter_compat_provider.py; tests/agent/test_tool_guardrails.py (fork's merged copy).
- tests/agent/lsp: 1 left failing after the fork-only modules were added, test_config_default_cap_reaches_the_service. It needs `lsp.max_servers_per_host` in hermes_cli/config_defaults.py, lane 12's file.
- tests/agent/test_fork_custom_toolsets.py: 4 passed (row 7's messaging and moa cases among them), 2 failed because mixture_of_agents needs the fork's tools/openrouter_client.py (`get_async_client`), not in the scratch copy.
- tests/agent/test_usage_unknown_null_container_exports.py and test_usage_unknown_persisted_export.py: 60 passed on the slice 1 tip; they need the fork's state schema, so they cannot run in the scratch copy.
- tests/test_managed_runtime_resolution.py: no unlisted site; the two stale-row tests fail in the scratch copy because it lacks fork files and apps/. Rerun at assembly.
- Throwaway probe (not committed), 9 passed: refusal marker reaches the caller of `ACPClient._run_prompt`; `cd <repo> && pytest` is recorded against <repo>; `env -u X -i` prefix; no toolset offers browser_exec or browser_vault; fork browser schema notes; host slot released on both broken-server paths even when shutdown raises; registry fields; scope-block hook fires.
- Not run: tests/agent/lsp/test_client_e2e.py on its own (it ran inside tests/agent/lsp). No suites.
