# Parity slice 1: assembly report (t_daac153c)

Candidate: branch `parity/s1/assembled` on ANG-Ventures/hermes-agent, one merge commit.
Parents: `05fb9c9f1457c9f22a85a08d72da352eb427362e` (fork) and `818c13be1dc4fd28987e1e881a9408224afd4535` (upstream v0.21.6).
Test totals and the red table are in section 9. Nothing was pushed to the integration branch or main.

## 1. What needs the operator first

1. **hermes-home needs one key before the merge is live.** `cron/runtime_state.py` RUNTIME_FIELDS now holds `last_failure`. The same list in ANG-Ventures/hermes-home `scripts/lib/cron_runtime_fields.py` (pinned at `7cd0d8af3c46`) does not. `tests/cron/test_runtime_fields_home_pin.py` stays red until the key lands there; then update `HOME_PIN` and `HOME_REF` in that test.
2. **Upstream's pre-release `solstice` provider is left out. Please confirm.** The fork's google-ai-ultra plugin replaced that pilot and answers to both of its names, `solstice` and `solstice-oauth`. With both present, `solstice-oauth` went to whichever plugin loaded last. I removed `plugins/model-providers/solstice/` so existing logins resolve as they do today. The other choice is to drop the two aliases and ship upstream's plugin.
3. **Archived kanban boards now leave a small `board.json`.** Upstream does this so a stale tab cannot bring a dead board back. `list_boards()` includes archived boards unless called with `include_archived=False`. Every caller in this repo that opens boards passes it or skips a missing database. Scripts in hermes-home that walk `kanban/boards/*` were not checked.
4. **Home Assistant rollout** (lane 01, first two FOLLOWUP lines) is not code and was not done here. It must happen before a gateway starts on this tree.

## 2. Steps

| Step | Result |
|---|---|
| 1 Reproduce the merge | Fingerprint matched: 230 unmerged paths, 418 hunks. |
| 2 Apply lanes 00 to 10 | All 11 applied, none refused. Lists compared against each lane's tree. Every `deleted` path is absent. |
| 3 Ground truth | 0 unmerged. 0 conflict markers, except the fixture `tests/test_audit_old_updater_imports.py`, which holds them on purpose. All Python compiles. JSON, YAML and TOML parse, except `web/tsconfig.app.json` and `web/tsconfig.node.json`, which allow comments and are the same upstream. |
| 4 Follow-ups | Section 3. |
| 5 Regenerate | `gen_gateway_contracts.py`, `build_model_catalog.py`, `dump_desktop_slash_registry.py`, `uv lock`. `uv lock --check` passes (328 packages). Changed files: `desktop-slash-registry.json`, `gateway-contract.generated.ts`, `gateway-contract.openrpc.json`, `model-catalog.json`. |
| 6 Silent-loss audits | Section 5. |
| 7 Registry gate | Section 6. |
| 8 Import sweep | 2,431 modules, each in its own process with no network, a read-only file system, a throwaway home and denied service commands. 2 fail to import (`plugins.platforms.discord.voice_mixer`, `plugins.platforms.telegram.update_admission`: the discord and telegram packages are not in the test environment); the fork tip fails on the same 2. Five more sandbox start errors were bwrap mount races, not imports. No module called a denied command. |
| 9 Tests | Section 7. |
| 10 Merge commit | Two parents, see the top. |

Also owed by the lane reviews:

- **actionlint** 1.7.12 on every workflow the slice touched: 3 findings, all three already on the fork tip.
- **TypeScript**: `tsc` clean for `web`, `ui-tui`, `apps/shared` and `tests-js`. `apps/desktop` and `website` were NOT RUN (outside the note's scope).

## 3. Follow-ups

Every FOLLOWUP line in lanes 01 to 10 was applied, except these:

| Lane | Line | What happened |
|---|---|---|
| 01 | Home Assistant rollout (2 lines) | Rollout work, not code. The version tag part is in section 8. |
| 01 | mem0 registry row | Left to t_11272f83, by operator note 3. |
| 02 | Runtime field list | Applied here. The hermes-home twin is open (section 1). |
| 06 | `test_voice_mode_platform_isolation.py` stub | Cosmetic, left. |
| 08 | `agent/message_sanitization.py` `__all__` | Already wrong on the fork tip, left. |
| 09 | tirith allowlist rows | Not needed: `tools/tirith_security.py` is gone. |
| 10 | `main_provider_setup.py` line 906 | Optional, left. |

Mandatory items:

- **Voice turns** (notes 5 and 6): `agent/route_binding.py` has the fork's lane-door check, the service-tier re-gate and the reasoning-config correction. Three tests in `tests/agent/test_voice_turn_route.py` fail on upstream's version of the file.
- **Lease tests** (note 6): both upstream cases in `tests/agent/test_turn_facade_lease.py` are rewritten and no longer wait on the real clock.
- **Review-label gate** (note 5): `scripts/ci/emit_review_status.py`, its test, `supply-chain-audit.yml` and `review-labels` in `PR_ONLY_JOBS` are back.

## 4. Operator decisions, as ruled

| Decision | Ruling applied |
|---|---|
| 01 phone numbers in memory | Fork kept: numbers pass on the memory hand-off, keys stay masked. |
| 04 board resolution | Fork kept: the database pin outranks an explicit board. |
| 04 goal mode, judge unreachable | Fork kept: retry, then block. |
| 06 same-model provider fallback | Fork kept: the cached agent stays. |
| 07 background review writes | Option (a), as the lane built it. |
| 07 two-second grace | Left out. Upstream's two tests for it are removed. |
| 08 turn lease while the database is locked | Fork kept. |
| 09 review-label gate | Kept. |
| 09 upgrade shards on pull requests | Fork's narrow path list, upstream's routing code, off switch kept. |
| 09 code-health job | It runs and shows its output, but cannot fail `lint` (advisory inside the workflow). |
| 10 signed-thinking replay on direct Anthropic | Upstream's. Two fork tests updated. |
| 10 Sonnet 5.5 with reasoning off | **PROBED** on the claude-alr relay, 16 output tokens each: `disabled` answers 400, `between_tools` answers 200. Upstream's value stays. |

## 5. Silent-loss audits

- **Symbols.** 14 fork names are absent from the whole merged tree. Renamed or centralised: `_TERMINAL_SQL` (now `_TERMINAL_STATUSES_SQL`), `_ManualCompressionInProgress` (now upstream's `CompressionBusy`), `_public_skill_entry` (lane 07's rewrite of the skill lookup). The rest are tests or test helpers whose subject upstream removed: honcho, openviking, home assistant, org skill mirrors, phantom boards. Real loss: 0.
- **Fourteen moved functions.** The fork's added lines are at the new place for all of them. Differences are the `_kb.` prefix after the module split. `_background_review_write_guard` follows ruling 4.
- **Duplicate names.** 0 function, method or test names duplicated in a file that were not duplicated on a parent.
- **Test files and names.** 5 upstream test files are absent, all fork removals: `test_stop_ends_background_delegations.py` (b3b4dc656c), `test_pin_kanban_board_env.py` (e34b8e77b6), `tests/agent/test_run_agent.py` (8f7c231c77, split), `tests/hermes_state/test_hermes_state.py` (split), and `test_run_agent_interrupt_hook.py`, which imports the split file. No test vanished that the other parent still had, except the ones a ruling or a follow-up removed by name.
- **Policy predicates spelled twice.** 465 pairs of same-named string sets compared. 0 pairs that agreed on a parent and disagree now.
- **Undefined names and types.** `ruff` F821/F811/F822/F823 and `ty`, compared with both parents: 5 and 26 new lines, all read. The undefined names are bound at runtime by the module splitter. No defect.

## 6. Merge seams nobody had seen

Each of these merged without a conflict and was wrong at runtime:

| File | Fault | Fix |
|---|---|---|
| `hermes_state_compression.py` | The compression child INSERT had 24 columns and 23 values, so every session rotation at compaction failed. | One placeholder added. |
| `hermes_cli/provider_catalog.py` | OAuth providers read as API-key ones when the model table had not been imported yet. Cron failure notices gave the wrong login command. | Import added. |
| `gateway/status.py` | Upstream's status flush did not wait for the fork's ordered write lane, so shutdown could finish before the last status was on disk. | The flush now waits for the lane, inside the same deadline. |
| `hermes_cli/models.py` | `/fast ultrafast` was accepted for a Codex session whose route carried no API mode, and the turn then sent no tier. | An unset mode counts as Codex's only mode. |
| `hermes_cli/goals.py` | A leftover upstream block read a name that is never bound; goal-mode kanban workers crashed (lane 04 found it). | Block removed. |
| `hermes_cli/kanban_db_workspace.py` | Upstream's scan of other boards opened their databases untracked, which can drop this process's locks. | Uses the tracked open. |
| `hermes_bootstrap.py`, `hermes_cli/plugin_host_child.py` | Three loops walked `sys.modules` live; another thread's import can break them. | They walk a copy. |
| `hermes_cli/kanban_db_workspace.py`, `kanban_worktree_add.py` | The fork's timed `git worktree add` skipped upstream's security guard (GHSA-7x36-8jrh-v4pw), so a repo's own hooks, fsmonitor and filters ran in the dispatcher. | The guarded environment is passed; the add is refused when the guard cannot be built. |
| `agent/agent_runtime_helpers.py` | `setup_choose` was missing from the list of tools that fire their own post-tool hook, so the hook fired twice. | Added. |
| `hermes_state_messages.py` | Upstream's fix for duplicated assistant rows after pruning did nothing here, because the fork loads history without timestamps. | A pruned row takes its timestamp from the parent row with the same call ids. |
| `tools/web_pdf_local.py`, `plugins/context_engine/lcm/runtime_identity.py` | Two child processes inherited stdin. | `stdin=DEVNULL`. |

## 7. Lane 02: the seven edits in `cron/jobs.py`

The operator's condition was a named test per edit, or UNTESTED. I reverted each edit in turn and ran nine cron test files: the existing tests caught none of the edits I measured (all seven were UNTESTED). I then wrote `tests/cron/test_store_health_sqlite_split.py`, which runs against the real SQLite store, and repeated the reverts against it:

| Edit | Test that fails without it |
|---|---|
| 1 SQLITE_FULL/READONLY become OSError | `test_a_full_disk_in_sqlite_surfaces_as_an_unwritable_store` |
| 2a row commit ends an outage only if last_probe set | `test_a_row_commit_ends_only_an_outage_that_stopped_dispatch` |
| 2b two-phase steps do not land | `test_the_first_step_of_a_two_phase_save_does_not_end_the_outage` |
| 3 unchanged save writes while degraded | `test_an_idle_recheck_confirms_recovery_with_an_unchanged_save` |
| 4 MISSED notice waits for the save | **UNTESTED** |
| 5 claim outage mark only for a real outage | **UNTESTED** |
| 6 recovery window waits for the other lane | `test_a_scan_keeps_the_recovery_window_for_the_other_lanes_one_shot` |
| 7 correction also fixes last_failure | `test_correcting_a_counted_run_clears_the_failure_it_stamped` |

Edits 4 and 5 stay UNTESTED: no test in either set fails without them. They are kept, as the operator asked.

## 8. Fork behaviours to give a registry row (deliverable C)

Kept by ruling, or broken by the merge and repaired:

| Behaviour | Pinning test |
|---|---|
| Phone numbers reach the memory provider as typed | `tests/agent/test_memory_sync_redaction.py::test_phone_numbers_reach_the_provider_as_typed_on_save_and_search` |
| Kanban database pin outranks an explicit board | `tests/hermes_cli/test_kanban_board_path_priority.py::test_dispatched_worker_board_arg_stays_pinned` |
| Goal mode retries an unreachable judge, then blocks | `tests/hermes_cli/test_kanban_goal_mode.py::test_cli_owned_worker_judge_500_retries_then_blocks_transient` |
| Same-model provider fallback keeps the cached agent | `tests/gateway/test_fast_off_command_during_fallback.py::test_two_turns_on_a_same_model_fallback_reuse_one_agent` |
| Shared skills outside curator scope refuse background writes | `tests/agent/test_curator_shared_scope.py` |
| A locked state database does not end a turn | `tests/agent/test_turn_facade_lease.py::test_refresh_tick_sqlite_lock_keeps_the_turn` |
| Voice turn behind a down lane door is refused | `tests/agent/test_voice_turn_route.py::test_a_voice_turn_is_refused_behind_a_down_lane_door` |
| Voice turn never carries the main route's service tier or effort | same file, `test_a_voice_turn_never_carries_the_main_routes_service_tier`, `test_a_refused_voice_route_never_leaves_its_effort_on_the_main_model` |
| Review-label gate | `tests/ci/test_emit_review_status.py` |
| Upgrade shards start on a pull request only for the fork's narrow list | `tests/ci/test_update_ci_routing.py::test_only_the_forks_narrow_list_starts_the_upgrade_shards_on_a_pr` |
| Compression child row is written | the compaction tests under `tests/agent/` |
| Cron failure notice names the OAuth login command | `tests/cron/test_cron_failure_notice_copy.py::test_auth_failure_names_the_pinned_provider_and_the_failing_profile` |
| Status flush waits for the fork's write lane | shutdown and status tests under `tests/gateway/`; no test names the lane itself, so the row needs one |
| Cron store health on the SQLite split | `tests/cron/test_store_health_sqlite_split.py` |
| Worktree add runs guarded in its own process group | `tests/security/test_gitspawn_config_injection.py`, `tests/hermes_cli/test_kanban_worktree_add_timeout.py` |
| google-ai-ultra answers to the `solstice` names | `tests/plugins/model_providers/test_google_ai_ultra.py::test_registers_ultra_and_leaves_fork_gemini_alone` |
| `tui_gateway/server.py` overrides of upstream siblings | `tests/fork_canaries/test_fork_canary_tui_server_overrides.py` (new) |

**Registry gate.** `docs/sync/fork-features.json` gained the sibling paths of the split files. The manifest lint reports no path or split-file error. It cannot collect the `*_ptb.py` ids in the normal test environment, because python-telegram-bot is not in it; those were run separately. A planted missing file turned the lint red, so the check works.

**Canary lane, plain group:** 2,357 ids, 3 red. One is fixed (`test_discord_branch_thread_merge.py`). The two in `tests/e2e/test_gateway_boot_preload_checkout_move.py` ran past their 60 s limit on this loaded host. Skipped, which the rule counts as red: 1 Windows-only id in `test_cron_script.py` and 4 in `test_restart_cascade.py` (they need `safe-restart.py` from hermes-home). The lane was not repeated on the final tree. **PTB group:** 5 of 5 passed with python-telegram-bot 22.8.

**Toolsets (operator note).** Read from the runtime registry, not by search: `messaging`, `moa`, `session_model`, `file_read` and `skills_read` resolve to their tools; `skill_search`, `mem0_remember`, `session_model` and `kanban_attachment_read` are registered. 94 tools in all.

## 9. Tests

One capped run at a time, 12 GB, on ci-box (load average 40 to 110). Each directory ran once on the tree of that moment, then the files with reds ran again after the fixes. **No single run covers the final commit.**

| Run | Passed | Failed | Note |
|---|---|---|---|
| `tests/agent`, `tests/ci` (second run) | 20,150 | 0 | After most fixes. |
| `tests/tools` | 13,859 | 28 | First run. |
| `tests/tui_gateway` | 2,847 | 2 | First run, plus 1 teardown error. |
| `tests/plugins`, `hermes_state`, `skills`, `context_engine` | 7,121 | 14 | First run. |
| `tests/run_agent`, `scripts`, `pm`, `security`, `providers` and smaller ones | 4,301 | 35 | First run. |
| `tests/test_*.py` | 3,022 | 4 | First run. |
| `tests/gateway` | about 12,000 | 15 to 16 | First run, triaged and fixed; no full second run. |
| `tests/hermes_cli` | about 19,400 | 225 | First run. Most came from `uv` missing on PATH; the red files ran again in two batches (28, then 3 of the last batch left). |
| `tests/cron`, `tests/tui_gateway`, `tests/hermes_state` and the files that had reds in the tools, plugin and run_agent runs | 9,072 | 33 | Second run. Six of the 33 (worktree-add timeout, plugin discovery) were fixed after it. |
| The files behind those six, plus the last edits (8 files) | 269 | 0 | Last run before the commit. |

### Red table

**A. Needs a decision or a code read (not cleared)**

| Test | What I saw |
|---|---|
| `tests/cron/test_runtime_fields_home_pin.py` | Waits for the hermes-home key (section 1). |
| `tests/plugins/test_kanban_workflow_matrix.py` (6 cases) | Upstream's new board table offers manual moves that the fork's server refuses: anything to `scheduled` without a wake time, and some moves out of `running` and `review`. The dashboard would show a move and the server would answer 400 or 409. |
| `tests/tools/test_turn_user_anchor_identity.py::test_real_compressor_restatement_keeps_the_original_as_the_anchor` | Upstream's compressor now folds the original prompt row into the summary, so the fork's turn anchor finds no original row after a compaction inside a turn. Effect on delivery not measured. |
| `tests/tools/test_fork_turn_prefix.py::test_captured_rows_are_not_written_for_the_rest_of_the_turn[ghost]` | A captured row still changes during the turn in the `ghost` case. I excluded the new row-id stamps; something else differs. Not traced. |
| `tests/tools/test_multiplex_tool_cache_scope.py::test_home_keyed_caches_serve_each_profile_its_own_config` | Upstream sends a `computer_use` screenshot to the auxiliary vision model when it does not know that the main model accepts images. The fork's test expects the main model for an unknown one. Claude relay lanes and the known OpenAI and Anthropic models route the same on all three trees. |

**B. Timing on a loaded host (likely, not proven)**

`tests/cron/test_restart_safe_worker.py::test_managed_gateway_restart_preserves_active_worker_and_single_side_effect`, `tests/run_agent/test_rate_limit_long_reset_failover.py` (7.5 s against a 5 s limit), `tests/tools/test_finite_delegation_outcomes.py::test_finite_batch_returns_parent_interruption`, `tests/tui_gateway/test_foreground_notification_snapshot.py` (1 case), `tests/tui_gateway/test_serve_exit_flush.py` (1.18 s against 0.9 s), `tests/test_kanban_watchers_session_origin_reuse.py` (past 60 s), the two boot-preload e2e tests (past 60 s). `tests/cron/test_cron_lanes.py::test_e2e_agent_and_script_callers_share_one_store` ran past its limit on the fork tip too.

**C. This test setup, not the tree**

- `tests/hermes_state/test_live_db_isolation_guard.py` and `test_routing_write_isolation.py` (1 case each): fail the same way on the fork tip, because HOME here is a sandbox.
- `tests/tools/test_mcp_windows_orphan_fix.py` (3), `test_mcp_stdio_encoding_handler.py` (1), and 17 `tests/pm` cases: the I/O guard sees my sandbox tool directory as a real hermes home. `test_mcp_death_supervisor.py` (3) is probably the same; I did not read its error.
- `tests/tools/test_web_keyless_fallback.py` (2), `test_fal_sdk.py`: optional SDK not installed. `tests/test_ci_overflow_acceptance_preflight.py`: the system python has no `yaml`.
- `tests/tools/test_bot_relay_windows_paths.py`: finds the `hermes` launcher my environment put in the tree.

**D. Red in the first run of `tests/scripts` and `tests/hermes_cli`, not cleared**

`tests/scripts/test_fresh_source_install.py` (3), `test_source_driver.py` (7), `test_bundle_native.py` (1), `test_run_tests_shell.py` (1): they build a real install, and I did not trace them. `tests/hermes_cli/test_shared_metrics_install_run.py::test_receipt_is_recorded_only_on_a_day_the_sender_can_ever_send` and `test_update_recovery_closure.py::test_a_stdlib_named_file_in_the_tree_never_runs_before_the_repair` (2, "a running git holds the index"): red in the last run, not traced.

## 10. Version tag

Without the `v0.21.6` tag the merged tree calls itself 0.13.0, and any plugin that asks for `hermes >=0.21.5` (Home Assistant does) is skipped. With the tag in the clone it reads 0.21.6. The fork does not have the tag. Push tag object `f27cdbce5ab63eafe8633b293a75151409da5769` (peels to `818c13be1d`) when the merge lands. I pushed no tag.

## 11. Not run, or not proven

- The whole suite on the final commit, and CI.
- Type checks of `apps/desktop` and `website`; macOS and Windows tests.
- A real gateway or dispatcher start on this tree.
- hermes-home scripts that walk the board directories.

Hours used: about 5. Extra branches I pushed and that can be deleted: `parity/s1/assembled-wip`, `parity/s1/assembled-wip2`.
