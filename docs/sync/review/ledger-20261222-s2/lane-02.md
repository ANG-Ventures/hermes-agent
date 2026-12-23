# Lane 02 (browser-vault), slice 2, card t_e4d026a0

Ruling R1: the fork keeps its own `browser_*` tools, identity leases, vault target checks and card masking. Upstream's
`browser_exec` stack comes in and is offered only with an explicit `browser.backend: browser-use`.

**Assembler:** `restored_from_fork` (a subset of `extra_edits`) names files upstream deleted, or in the case of
`tools/browser_tool_install.py` replaced by a stub. Many are byte-identical to 387f58d33da3, so this branch's DIFF does not show
them. Copy every path in `resolved` and `extra_edits` from the branch TREE, not from the diff.
Lint normalising (R4) was not used on any file.

## Files

| File | Choice and why | Residual risk |
|---|---|---|
| tools/browser_tool.py | Fork file kept. Extension-router hooks removed (extension control is deleted), `record_browser_call` follows upstream's new signature, `redact_browser_typed_text_for_display` moved here from agent/display.py (upstream deleted it), Bot Desktop env for agent-browser applied here because upstream's `desktop_env` no longer does it | none known |
| tools/browser_camofox.py | Fork file kept, the redaction import repointed | none known |
| tools/browser_tool_cdp.py | Fork file kept. `/browser connect` no longer sets the env var, so the override is read from upstream's live store, after the lease | none known |
| tools/browser_tool_session.py | Fork file kept; Chromium path from `agent_browser_chromium()` | none known |
| tools/browser_tool_lifecycle.py, tools/browser_tool_real_profile.py | Fork files kept unchanged | none known |
| tools/browser_use_cli.py | Upstream structure. Put back: route record and vault driver query, scoped daemon name, `selection_execution`, human re-admission, supervisor returned. Mode gate added | `set_browser_use_mode` dropped: its only callers, the `/browser use` verbs, are gone upstream |
| tools/browser_vault_tool.py | Fork's five tools kept under their names, with the page binding. Taken from upstream: plugin page backends, `fill_context`, plugin error refusals, and the origin check before a one-time code is minted | Upstream's tab probes (`_deep_probe`, `_TAB_PROBES`, `_focus_bound_origin`) left out: the fork binds the exact page by witness instead. Upstream's single `browser_vault` tool (`_handle_vault`, `BROWSER_VAULT_SCHEMA`) left out by R1 |
| agent/vault_login_classifier.py | Both: fork's same-origin frame walk and upstream's shadow-root walk, combined; frames inside shadow roots are covered and checked for visibility through their host | none known |
| agent/vault_backends/onepassword.py | Fork's: always names the vault, fresh listing before each read. Upstream's `_item_selector` does the same with a cached listing and is left out. Upstream's service-account auth fix is in | none known |
| agent/vault_backends/base.py | Fork's refusal in `resolve_secret`, upstream's annotations | none |
| tools/browser_supervisor.py | Fork's deadline and dispatch guard, upstream's rest | none known |
| tools/bot_desktop/browser.py | Upstream's launcher sandbox policy and shared flags, plus the fork's keychain flags and the agent-browser helpers. `AGENT_BROWSER_PROFILE` and `AGENT_BROWSER_EXECUTABLE_PATH` still apply when the config key is unset | none known |
| tools/bot_desktop/sandbox_host.py | Fork's per-login private root, on upstream's `streams.sandbox_temp_dir` | ssh sandbox start not exercised |
| tools/bot_mode_dm.py | Upstream's `wake` choice and the fork's `_completion_required` (now only when watched) | none known |
| tests/tools/test_bot_desktop_placement.py | Union | not run |
| tests/tools/test_startup_latency_regressions.py | Fork's deterministic test, upstream's import form | not run |
| tests/tools/test_browser_real_profile.py | Upstream's version (tests the new session module) plus the fork's container fixes | not run |
| tests/tools/test_browser_tool_real_profile.py | NEW: the 30 fork tests of the kept `browser_tool_real_profile` path, moved out of the file above unchanged | not run |
| tests/tools/test_browser_camofox.py, tests/tools/test_browser_snapshot_threshold.py | Fork files kept | not run |
| tests/gateway/test_browser_control_broker_hardening.py | Deleted, as the manifest note says | none |
| tools/browser_extension_router.py | Upstream's deletion accepted, nothing imports it | none |
| tools/browser_session_cdp.py (extra) | The lease wins over every CDP override; a pool-placed loopback endpoint is not dialled from here | none known |
| tools/browser_session_lifecycle.py (extra) | Per-turn, per-profile and shutdown cleanup also closes the built-in tools' sessions. Without this they leaked, because every caller now imports this module | none known |
| tools/browser_cdp_tool.py (extra) | Offered when either browser tool set is available and a CDP URL is set | test_browser_cdp_tool.py patches only `browser_exec_available`; its availability test needs both gates |
| tools/browser_tool_install.py (restored) | Fork module instead of upstream's stub. It carries `agent_browser_runnable` (gone from hermes_constants) and tolerates a PM without an agent-browser recipe. The frozen updater name `warm_agent_browser_npx_cache` is still there | see the pm FOLLOWUP |

`extra_edits` read and left as merged: browser_lease, browser_session, browser_session_real_profile, browser_session_sandbox,
browser_use_shot, browser_use_target, rail_preflight. Their imports resolve once the restored modules are present.

## Where the fork tools attach to upstream's changed code

- Registry: 10 `browser_*` tools, `browser_lease_release` and 5 `browser_vault_*` in toolset `browser`; `browser_cdp` and `browser_dialog` in `browser-cdp`; `browser_exec` in `browser-use`, check function `browser_exec_offered`.
- Toolsets: `toolsets.py` (lane 01). Config keys still read: `browser.backend`, `browser.camofox.*`, `browser.cdp_url`, `browser.engine`, `browser.headed`, `browser.executable_path`, `browser.user_data_dir`, and the `AGENT_BROWSER_*` env.
- Gateway and CLI `/browser connect`: `set_live_cdp_override` and `cleanup_profile_browsers`, both now reach the fork tools.
- Turn cleanup: `run_agent.cleanup_browser` comes from `browser_session_lifecycle`. Metrics: `record_browser_call`.
- The gateway's browser extension control methods are gone (upstream's deletion).

## Checks

- Conflict fingerprint reproduced: 24cfa78d683c...
- All four marker tokens: 0 in every resolved, extra and new file. All compile. No duplicate function or test names.
- Names against both sides: no fork-only name lost, except the tests moved to test_browser_tool_real_profile.py. Other names missing are listed above, or were removed upstream (`_delivery_lock`, `_run_local_turn`, `_blocked_url_in_code`, `_camofox_active`, `_reach_sandbox_cdp`, `_resolve_lightpanda_cdp`, `_resolve_managed_chromium_cdp`, `_resolve_local_engine_cdp`).
- No pytest file was run: `hermes_cli.config` and others still hold markers in the staged tree.
- Instead, scripts were run in a scratch copy where OTHER lanes' conflicted files were filled with upstream's side. That is not the final assembly.
  - Real Chromium, `browser_navigate` then `browser_vault_fill`: 1 field filled, value length 11, 0 stamps left, session closed by the per-turn cleanup.
  - Same with `browser.backend: browser-use` through `browser_exec`: 1 field filled, value length 11, 0 stamps left.
  - Default config: `browser_exec` not offered. Lease selected but dead: both CDP readers return the dead URL, not the configured one.
  - Fill script on a page with frames and shadow roots: visible ones filled, hidden ones not; hiding a walked frame before the fill refused it and wrote nothing.
  - These runs called `browser_vault_list` once per mode, which also listed the host's real 1Password items (metadata only, no secret read).
- `tests/cli/test_chrome_launcher_keychain_guard.py`, its functions called directly in the staged tree: 2 pass, 1 fails on `tools/browser_launcher.py` (FOLLOWUP).
- Not exercised: 1Password reads, one-time codes, card fills, Camofox, identity leases against a real lease, ssh sandbox, macOS.

## Follow-ups for other files

FOLLOWUP: pm/packages.py needs the fork's agent-browser recipe back, with its pm/lock.json entry and the agent-browser parts of pm/cli.py, pm/install.py and pm/package.py. All merged clean to upstream's deletion. Without it a host with no agent-browser on PATH loses every built-in browser tool. Restore tests/pm/test_agent_browser_package.py with it.
FOLLOWUP: toolsets.py (lane 01) needs the fork's browser names kept in the core list (10 browser_* tools, browser_lease_release, 5 browser_vault_*), and must not list upstream's browser_vault, which is not registered.
FOLLOWUP: model_tools.py (lane 01) needs the fork's browser rewriters back: _rewrite_browser_navigate, the browser_type and browser_vault_list / browser_vault_fill entries, the vault note naming those tools, and the browser_tools legacy group. Upstream's keys on browser_vault never match here.
FOLLOWUP: hermes_cli/config_migrations_browser.py (no lane) needs steps to be no-ops on fork configs (R1): keep browser.backend and browser.camofox, do not move AGENT_BROWSER_* settings, also not through adopt_agent_browser_env. Needs a test; tests/hermes_cli/test_config_migration_52_browser.py and test_config_browser_env_first_stamp.py pin upstream's behaviour.
FOLLOWUP: hermes_cli/config_defaults.py (lane 12) needs browser.backend (empty, meaning the built-in tools) and the browser.camofox section kept; hermes_cli/cli_config_load.py (no lane) lost its camofox defaults.
FOLLOWUP: agent/chat_completion_helpers.py (lane 20) cleanup_task_resources reads headed mode from browser.headed only; it must also honour AGENT_BROWSER_HEADED (tools.browser_tool_cloud._is_headed_mode), or a headed built-in session closes after each turn.
FOLLOWUP: hermes_cli/tools_config.py (lane 01), tools_config_providers.py, tools_config_post_setup.py, nous_subscription.py, setup_summary.py, doctor_tools.py, doctor_live.py and subcommands/tools.py (no lane) lost the agent-browser and Camofox setup rows, hooks and health checks.
FOLLOWUP: tests/cli/test_chrome_launcher_keychain_guard.py (no lane) fails on tools/browser_launcher.py, which passes the two flags through constants and leaves them out for real profiles on purpose. The test must learn that file.
FOLLOWUP: tests/tools/test_browser_vault_plugin_isolation.py, tests/tools/test_bot_desktop_browser_fence.py and tests/tools/test_browser_cdp_tool.py (no lane) call upstream's single browser_vault tool, _handle_vault, or the old availability gate; repoint them at the fork's tools.
FOLLOWUP: about 20 tests/tools/test_browser_*.py files merged to upstream's version and now test only the new session modules (cleanup, cdp_override, headed_mode, hybrid_routing, orphan_reaper, ssrf_local and others). The kept built-in tools lost that coverage; restore the 387f58d33da3 copies under new names.
FOLLOWUP: tools/web_tools_truncate.py (lane 07), plugins/web/firecrawl/provider.py, agent/file_safety.py and the locales tips lost hints that name browser_navigate or browser_vault_fill. Text only.

OPERATOR-DECISION: `browser.backend` unset. Before the merge, unset meant browser_exec wherever browser-harness was importable (or BROWSER_USE_API_KEY was set), else the built-in tools. Now unset always means the built-in tools, as R1 asks. A host that runs browser_exec today through the unset default changes to the built-in tools; it keeps browser_exec by setting browser.backend: browser-use. The Studio runtime has no browser-harness and no profile there sets the key.
