# lane 17 WIP (t_6f5becd4), stopped for the ci-box power-off. Delete this file from the final commit.

DONE: all 13 lane files + the fork browser modules resolved, 0 markers, all compile, all imported. 34 of the files
here are extra edits (everything in this commit that is not in the lane's `files`). tools/browser_session_lifecycle.py deleted.
`bots/desktop/runtime.py`, `tools/message_agent_tool.py`: read, no change needed.

LEFT
1. Ledger lane-17.md, manifest lane-17.json (files in this diff), name comparison against both sides, final commit on parity/s3/lane-17.
2. tests/tools/test_browser_eval_shim_args.py: 1 red, "tools.browser_session has moved" (string not found by grep; not looked at yet).
3. Re-run after last edits: every file in this diff, plus tests/tools/test_browser_{open,orphan,private,process,profile_scope,real_profile_pin,redact,secret_exfil,snapshot*,ssrf*,suspect*,tool_real*,type*,use_*}.py (the first sweep had not reached them).
4. The merged code with the fork harness 502ea12 (0.1.13 + lease) instead of 0.1.16: not tried.

DESIGN
- browser_use_cli: BU_NAME stays the fork's hash (_scoped_daemon_name); new `_daemon_labels` maps daemon -> session name so upstream's
  teardown and idle expiry find it. dispatch(): harness lease outside, selection_execution inside. Unnamed daemons now expire when idle
  (upstream exempts its single per-profile one; the fork has one per task). `_driver_query` gets an empty workspace (#157913).
- supervisor.evaluate_runtime takes session_id (upstream) and target_id/deadline/dispatch_guard (fork), returns `document`;
  focus_page returns session_id and target_id.
- browser_use_target: requests carry `owner`; TargetView accepts session_id/await_promise and has current_page_session (for lane 01).
- keychain guard test now scans browser/ too.

FOLLOWUP
- pyproject.toml (lane 02) + uv.lock: upstream pins browser-harness 0.1.16, which has NO selection-lease IPC ("unknown request 'lease_acquire'",
  protocol 2), so vault fills in browser-use mode are refused (fail closed). OPERATOR-DECISION: keep the fork pin 502ea12 or rebase the lease on 0.1.16.
  Red until then: test_browser_use_lease_contract.py (2).
- tools/browser_vault_tool.py (lane 01): supervisor contract above. Red until lane 01: test_browser_use_vault_target (5),
  test_browser_use_vault_transaction (3: callback_failure x2, native_selection), test_builtin_browser_bot_desktop_fence (2 vault tests),
  test_browser_vault_{browser_use,target,cli_target} (old import tools.browser_supervisor), plugin_isolation (not analysed).
- agent/delegation_context.py (lane 06): must keep the fork's spare_dispatched_workers + _live_dispatched_worker_roots, or every host tree-kill
  raises ImportError. With both appended in the scaffold, 9 tests/browser files went green.
- gateway/run_config_loaders.py: needs provider_routing_agent_kwargs (test_browser_profile_live_cdp).
- lane 45 toolsets: test_builtin_browser_offered_by_default (2). lane 37: test_bot_desktop_placement, test_bot_desktop_private_root,
  test_browser_lease* (old imports; test_browser_lease 1 red not analysed). lane 50: test_builtin_browser_real_profile_pin.
  lane 21: test_shared_metrics_loop (kanban_db._worker_processes). test_browser_vault_cards: VaultItemMeta has no `category`.

BASE 3307790714c3: test_browser_use_vault_transaction 4 red there too (3 fake signatures lacked force_local_sidecar; fixed here).
TEST METHOD: scaffold.sh 17, uv sync, then per file: test-gate --local env -u HERMES_HOME HOME=<tmp> .venv/bin/python -m pytest <file> -o addopts=
