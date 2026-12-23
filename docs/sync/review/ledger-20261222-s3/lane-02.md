# Lane 02 (build-tests), card t_96faeb3c

28 files / 42 hunks resolved, 2 extra edits. Conflict fingerprint matched the brief (cfc9b604f4d8...). Base 3307790714c3, theirs 8868ca718caa.
The commit is not buildable alone. A second commit on the branch only corrects this ledger and the manifest's follow-up list (no force-push allowed).

## Files

| File | Choice and why | Residual risk |
|---|---|---|
| batch_runner.py | the fork's `VALID_REASONING_EFFORTS` instead of upstream's literal list; it already holds upstream's new `persistent` | none known |
| evals/api_delegation_http_probe.py, evals/api_delegation_sync_probe.py | upstream's, byte for byte: new store API and `agent.subagents.batch` import | not run (live probes) |
| hermes_bootstrap.py | upstream's, byte for byte: its eviction loop covers the fork's `list()` copy | none known |
| hermes_logging.py | union: upstream's code plus the fork's `session_context_handback`, `_resolved_home_str` (registry row 60) and served-secret stamp | none known |
| hermes_yaml.py | union: upstream's loaders plus the fork's `compose` | `compose` does not call upstream's new `_release_loader`; not changed |
| pm/index_config.py | union: the fork's `UV_LINK_MODE` added to upstream's allow list | none known |
| pm/network.py | upstream's, byte for byte: same value on both sides | none known |
| pyproject.toml | upstream's structure and pins (pydantic 2.14.4, setuptools 84.2.1, quickjs-ng). Fork kept: browser-harness commit 502ea129, `mem0` extra, pyyaml test pin, `[tool.ruff]` (the blocking CI job reads it, slice 2), pytest marks | uv.lock must be regenerated, FOLLOWUP |
| web/package.json | upstream's `run-tsrs.mjs` launcher, with the fork's one `-p` per referenced project | none known |
| ui-tui/src/domain/messages.ts | union of imports; the fork's confab notice event kept | none known |
| ui-tui/src/__tests__/createSlashHandler.test.ts | upstream's file plus the fork's two `/browser use` rows. Upstream's "removed /browser use" case is out because the fork keeps that command | none known |
| ui-tui/src/__tests__/virtualHistoryOffsetCache.test.ts | upstream's, byte for byte | none known |
| tests/conftest.py | union. Keychain-item stub sits in the fork's per-module loop; the state-db guard uses upstream's `guarded` loop with the fork's `_inherited_home_path`; `_pin_codex_context_policy_advertised` kept (lane 20 asked). A stale comment with no code under it is dropped | widest file of the lane; every test loads it |
| tests/_fixtures/live_system_guard.py | upstream's conflict hunk (fails closed on an unreadable PID) inside the fork's lazy child snapshot | none known |
| tests/fakes/platforms/discord_standin.py | both: upstream's `Via` header and message bucket, the fork's `_bucket_headers()` on every other answer | the e2e tests that use it need discord.py, not run |
| tests/e2e/core/tui_pty/_helpers.py | the fork's `child_base_env()` credential scrub, now built on upstream's `hermes_child_env` | not run (tmux) |
| tests/e2e/core/cli_tmux/test_resize_scrollback.py | upstream's, byte for byte | not run (tmux) |
| tests/e2e/core/upgrade/test_upgrade_path.py, tests/e2e/core/upgrade/handoff/_handoff.py | upstream's `upgrade_base()`; the fork's `_nearest_release_tag` is out because `release_tags(before=True)` reads every parent of a merge | not run |
| tests/e2e/core/upgrade/test_fresh_process_entrypoints.py | the fork's psutil_android test kept | 19 of 22 cases skip without bubblewrap |
| tests/e2e/core/chaos/test_agent_turn_liveness.py | upstream removed the retry-bound test, so it and its import go; the fork's `HUNG_TOOL_TIMEOUT_S` and slow_test mark stay | none known |
| tests/e2e/core/providers/test_catalog_matrix_0.py | upstream's `discovered_dirs` check plus the fork's `is_discoverable_plugin_dir` filter | see the test table |
| tests/pm/test_cold_runtime_e2e.py | upstream's file list plus `hermes_test_context.py`; the fork's `MALLOC_ARENA_MAX` kept | none known |
| tests/providers/test_installed_plugin_discovery.py | upstream's, byte for byte (`isolated_provider_registry` replaces the fork's `_clear_provider_caches`) | needs lane 20's fixture edit |
| tests/providers/test_registry_home_scope.py | upstream's `DEEPSEEK_API_KEY` in place of gemini, with the fork's `keep_generation` | none known |
| tests/test_batch_runner_checkpoint.py | the three cases upstream removed go (the fork never changed them); the fork's max and ultra effort tests stay | none known |
| tests/test_tests_tree_layout.py | `website` becomes `docs_site`; the fork-only test folders stay listed | none known |

Extra edits (no lane owns them; at 03:15 PST no other lane branch touched them):

- tests/fixtures/child_env.py: reads `environ_snapshot()`, so the fork's thread-safe copy of the environment also covers upstream's `hermes_child_env`.
- .github/scripts/check-typecheck-files.mjs: lists workspaces with pnpm instead of npm and counts `run-tsrs.mjs` commands as well as `tsc`. Without this it would find nothing to check after the pnpm move (R3-9).

## Registry features

- Row 60, the LogRecord factory resolves the hermes home once per raw path: kept, `_resolved_home_str` with `functools.lru_cache` in hermes_logging.py. Test: tests/test_log_record_factory_resolve_cache.py, 3 passed.

The 8 fork names other files import from tests/conftest.py all still exist (tests/test_lane_door_connect_guard.py, test_tmp_root_hermeticity.py and test_worker_home_sandbox.py pass).

## Fork behaviour carried, and the test that covers it

None of these tests was checked by reverting the fork behaviour.

- Reasoning efforts max and ultra in batch_runner: tests/test_batch_runner_checkpoint.py.
- Served secrets masked in logs: tests/agent/test_redact_served_replies_logs.py.
- NO-GUARD: `hermes_yaml.compose` for in-place config edits. tests/hermes_cli/test_config_set_preserves_comments.py covers it only once hermes_cli/config.py calls it again, see the lane 03 follow-up.
- `UV_LINK_MODE` passed through: tests/pm/test_index_bridging.py.
- browser-harness lease commit: tests/tools/test_browser_use_lease_contract.py.
- Discord rate-limit headers in the stand-in: tests/plugins/platforms/test_discord_standalone_rate_limit.py names `_bucket_headers`.
- Lane door guard, worker home sandbox, temp root checks in conftest: the three test files named above.
- Confab notice in a reloaded transcript: the three ui-tui confab-notice test files.
- NO-GUARD: `hermes_logging.session_context_handback`; no test names it.
- NO-GUARD: the lazy child snapshot in live_system_guard.py; no test names it.
- NO-GUARD: `child_base_env()` in the tui_pty helpers has tests/e2e/core/tui_pty/test_child_env_scrub.py, but it skipped here (no tmux, no ui-tui build).
- NO-GUARD: the `[tool.ruff]` block, `mem0` extra and pyyaml pin in pyproject.toml; only the CI jobs that read them would notice.

## Follow-ups

- FOLLOWUP: `tools/terminal_tool.py`, line 146, the import inside the wait-limit helper. lane 37: import `_EXECUTOR_DEADLINE_MARGIN_S` from `terminal_backends.process_registry_wait` (lane 27 put it there), not from `terminal_backends.process_registry`. As it stands terminal calls fail with ImportError. With this one line changed, tests/e2e/core/chaos/test_agent_turn_liveness.py goes from 2 failed, 20 passed to 22 passed.
- FOLLOWUP: `gateway/session_persistence.py`, _settle_loaded_routes, line 760. lane 34 (seen in its wip branch ec327fa3f83e, may be fixed in the final one): it calls `self._seed_chat_model_pins(entries)`, but gateway/session.py only defines `_seed_chat_model_pins_locked(self)`. The gateway dies at boot. Add the method or call the existing one.
- FOLLOWUP: `uv.lock`, whole file. assembler: regenerate with `uv lock` (uv 0.13.5) after pyproject.toml is in. It resolves: browser-harness goes to the fork's 0.1.13 commit, mem0ai 2.0.10 and its dependencies are added, pyyaml 6.0.4 becomes 6.0.3.
- FOLLOWUP: `tests/_fixtures/provider_registry_isolation.py`, whole file. assembler: take lane 20's version. Lane 02's wip branch had an equivalent edit; it is not in this branch.
- FOLLOWUP: `hermes_cli/config.py`, line 3076 in lane 03's branch, the in-place scalar edit. lane 03: it builds its own `YAML(typ="safe", pure=True).compose(text)` with the comment "hermes_yaml has no composer". hermes_yaml.py does have one: lane 02 kept the fork's `compose`, which also sets YAML 1.1. Call `hermes_yaml.compose(text)` as the fork does; otherwise `compose` has no caller.

## Decisions

- OPERATOR-DECISION: browser-harness. Upstream moved to 0.1.16; the fork pins its own commit (0.1.13 plus the lease calls that the browser tools need). Kept the fork's pin. The alternative is to rebase that commit onto 0.1.16 in Kyzcreig/browser-harness, after this merge.

## Tests

Last run on ace-media, one file at a time through test-gate, in the staged merge with every pushed lane branch laid on top (final branch, else wip, as of 03:20 PST) and `uv lock` re-run. The JavaScript rows are from the previous run on msa2-1, with the same lane 02 files. "Skipped" counts are Windows-only cases unless noted.

| Test file | Result | Class of the reds, or why not run |
|---|---|---|
| tests/providers/test_registry_home_scope.py | 3 passed | was 1 failed, 2 passed in the older half-merged tree; cause not traced, green with the other lanes' files in |
| tests/providers/test_installed_plugin_discovery.py | 9 passed | |
| tests/test_batch_runner_checkpoint.py | 7 passed | |
| tests/test_worker_home_sandbox.py | 4 passed, 1 skipped | |
| tests/test_tmp_root_hermeticity.py | 3 passed | |
| tests/test_tests_tree_layout.py | 2 passed | |
| tests/test_lane_door_connect_guard.py | 36 passed | |
| tests/test_hermes_logging.py | 49 passed, 4 skipped | |
| tests/test_log_record_factory_resolve_cache.py | 3 passed | |
| tests/agent/test_redact_served_replies_logs.py | 23 passed | |
| tests/test_hermes_yaml.py | 22 passed | |
| tests/test_hermes_bootstrap.py | 54 passed, 8 skipped | |
| tests/pm/test_network.py | 45 passed | |
| tests/pm/test_index_bridging.py | 7 passed | |
| tests/pm/test_cold_runtime_e2e.py | 2 passed | |
| tests/gateway/test_discord_standalone_rate_limit.py | 3 passed | |
| tests/tools/test_browser_use_lease_contract.py, tests/plugins/platforms/test_discord_standalone_rate_limit.py, tests/hermes_cli/test_config_set_preserves_comments.py | 23 passed together | |
| tests/e2e/core/chaos/test_agent_turn_liveness.py | 2 failed, 20 passed; 22 passed with the terminal_tool.py follow-up applied | lane 37, FOLLOWUP |
| tests/e2e/core/providers/test_catalog_matrix_0.py | 16 failed, 1 passed, 3 skipped | the one that passed is the test this lane resolved. In the 16 provider rows the gateway never serves; the one gateway log read (row `actual`) shows the lane 34 crash, FOLLOWUP |
| tests/e2e/core/upgrade/test_fresh_process_entrypoints.py | 3 passed, 19 skipped | no bubblewrap sandbox on this host |
| tests/e2e/core/cli_tmux/test_resize_scrollback.py | skipped | no tmux |
| tests/e2e/core/tui_pty/test_child_env_scrub.py | 4 skipped | no tmux, no ui-tui build |
| tests/e2e/core/platforms/test_discord_standin_ratelimit.py | skipped | discord.py not installed |
| tests/e2e/core/upgrade/test_upgrade_path.py and the handoff tests | not run | they run the real updater and need the sandbox |
| ui-tui vitest: createSlashHandler, virtualHistoryOffsetCache, three confab-notice files | 188 passed | |
| web typecheck | clean | |
| node .github/scripts/check-typecheck-files.mjs | all 8 commands check at least one file | |

## Checks before the push

Markers (all four tokens), compile or parse, duplicate names, function names against both sides. Every `missing_fork` name is one upstream removed and is explained above, or a ui-tui case upstream deleted or changed that the fork never edited. The one `missing_upstream` name is the `/browser use` case above.

    .github/scripts/check-typecheck-files.mjs: markers=0
    batch_runner.py: markers=0 compiles dup=[] names=33
    evals/api_delegation_http_probe.py: markers=0 compiles dup=[] names=4 SAME-AS-THEIRS
    evals/api_delegation_sync_probe.py: markers=0 compiles dup=[] names=1 SAME-AS-THEIRS
    hermes_bootstrap.py: markers=0 compiles dup=[] names=30 SAME-AS-THEIRS
    hermes_logging.py: markers=0 compiles dup=[] names=67
    hermes_yaml.py: markers=0 compiles dup=[] names=14
    pm/index_config.py: markers=0 compiles dup=[] names=14
    pm/network.py: markers=0 compiles dup=[] names=4 SAME-AS-THEIRS
    pyproject.toml: markers=0 parses
    tests/_fixtures/live_system_guard.py: markers=0 compiles dup=[] names=27
    tests/conftest.py: markers=0 compiles dup=[] names=127
    tests/e2e/core/chaos/test_agent_turn_liveness.py: markers=0 compiles dup=[] names=23 missing_fork=['test_retry_bound_matches_config']
    tests/e2e/core/cli_tmux/test_resize_scrollback.py: markers=0 compiles dup=[] names=9 SAME-AS-THEIRS
    tests/e2e/core/providers/test_catalog_matrix_0.py: markers=0 compiles dup=[] names=3
    tests/e2e/core/tui_pty/_helpers.py: markers=0 compiles dup=[] names=57
    tests/e2e/core/upgrade/handoff/_handoff.py: markers=0 compiles dup=[] names=50 missing_fork=['_nearest_release_tag']
    tests/e2e/core/upgrade/test_fresh_process_entrypoints.py: markers=0 compiles dup=[] names=30
    tests/e2e/core/upgrade/test_upgrade_path.py: markers=0 compiles dup=[] names=36 missing_fork=['_nearest_release_tag']
    tests/fakes/platforms/discord_standin.py: markers=0 compiles dup=[] names=69
    tests/fixtures/child_env.py: markers=0 compiles dup=[] names=2 [not in fork]
    tests/pm/test_cold_runtime_e2e.py: markers=0 compiles dup=[] names=6
    tests/providers/test_installed_plugin_discovery.py: markers=0 compiles dup=[] names=9 missing_fork=['_clear_provider_caches'] SAME-AS-THEIRS
    tests/providers/test_registry_home_scope.py: markers=0 compiles dup=[] names=9
    tests/test_batch_runner_checkpoint.py: markers=0 compiles dup=[] names=17 missing_fork=['TestSaveCheckpoint.test_creates_parent_dirs', 'TestSaveCheckpoint.test_no_temp_files_left', 'TestSaveCheckpoint.test_writes_valid_json']
    tests/test_tests_tree_layout.py: markers=0 compiles dup=[] names=3
    ui-tui/src/__tests__/createSlashHandler.test.ts: markers=0 dup=[] names=83 missing_fork=['clears a per-section override on /details <section> reset', 'hot-swaps the live indicator when /indicator <style> succeeds', 'treats /session (singular) as an alias of the sessions overlay'] missing_upstream=['answers the removed /browser use with usage instead of an RPC']
    ui-tui/src/__tests__/virtualHistoryOffsetCache.test.ts: markers=0 dup=[] names=18 SAME-AS-THEIRS
    ui-tui/src/domain/messages.ts: markers=0
    web/package.json: markers=0 parses
