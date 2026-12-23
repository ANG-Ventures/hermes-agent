# Resolution brief: parity slice 2 (upstream v0.23.0), 2026-12-22

Card t_cb93d7ee opened this slice. Tracker: t_e6213bba. The lane manifest is `docs/sync/review/LANES-20261222-s2.json`. It is the authority on who owns which file.

## Reproduce the conflict set

Work in your own clone of ANG-Ventures/hermes-agent with the upstream tag v0.23.0 fetched.

    git checkout --detach 387f58d33da35a7f2f7b0b29b0caa3e5e5d5efce
    git merge --no-commit --no-ff 2bd378ed1b8d6bf2192cb26e0a55ff3091e6bd19
    git ls-files -u | sha256sum

The last command must print `24cfa78d683cc7b68d1a6d226f70483e1bbf2d01c84508fd6da7bd2b96dceb53`. If it does not, stop and report your git version and config (this was measured with git 2.53.0, default config, rerere off).

The first commit is the slice 1 tip. The closure card adds commits on top of it on `parity/s1/closure`. Do not use them: the assembler rebases onto them later.

Never commit that merge. Resolve your files, copy them out, `git merge --abort`, branch `parity/s2/lane-NN` from the commit above, copy them in, make one commit, push. No force-push, no `git stash`, no push to the integration branch or main.

`git merge --abort` refuses when you edited a file that had merged without a conflict (your `extra_edits` usually are such files). After copying your files out, run `git checkout -- <that file>` and abort again. I hit this myself.

**Put your card id in the commit subject**, for example `parity s2 lane 07 (t_xxxxxxxx): ...`. A lane branch whose commit does not name its card cannot be closed.

Push to the https URL of the repository. If a push is refused with a `push-timeout` text, wait two minutes and try again, up to five times, then attach a git bundle.

## What you may edit

Your `files` and your `extra_edits`. Nothing else. If a fix belongs in another file, write a `FOLLOWUP: <file> needs <change>` line in your own ledger, `docs/sync/review/ledger-20261222-s2/lane-NN.md`. A call you cannot make is an `OPERATOR-DECISION:` line there. Do not edit the lane 00 ledger.

Next to the ledger, write `lane-NN.json` with the lists `resolved`, `deleted`, `extra_edits` and `followups`. The assembler applies only what that file lists.

Take `extra_edits` files from the staged merge tree, not from the slice 1 tip: many are new upstream modules.

## Method per conflict class

The `kinds` counts in the manifest tell you the shape of each file's hunks. Get the base text with `git checkout --conflict=diff3 -- <file>` before you start on it.

| Class | Rule |
|---|---|
| add (both sides added, base empty) | Usually keep both. Then search the whole file for each name you kept: git can leave a second copy outside the markers. |
| udel (upstream removed it, fork kept or changed it) | Find the upstream commit and why. Subject gone: drop it. Code moved: carry the fork change to the new place. |
| fdel (fork removed it, upstream kept or changed it) | Find the fork commit. A deliberate fork removal stays removed. |
| sem (both changed the same text) | Read both histories. Upstream's structure wins and the fork behavior is put back into it. Never pick a side blind. |
| UD, DU, AA files | The manifest `notes` say where the logic went and what is proposed. |
| Tests | Keep the union. Drop a fork test only when its subject is gone, and name the replacement in your ledger. |
| Workflows | Fork CI layout wins (runner variables, merge_group, sliced matrix). Take upstream steps that fit it. No `blacksmith-*` label and no upstream larger-runner label. |

Upstream copies of a fork feature are canonical (doctrine D2): start from theirs and re-apply only the real fork deltas.

A space-ignoring merge is never allowed. It drops one side and looks clean.

## Linter noise

Upstream ran an automatic linter fix over 2,366 files (d76cce4f11, first in v0.21.7). Many `sem` hunks are only that: `Optional[X]` became `X | None`, `timezone.utc` became `UTC`, lines were rewrapped.

You can remove that noise before you read a file. Run upstream's own config with safe fixes on the base and the fork copy, then merge the three:

    # ruff 0.15.22, the version upstream pins at the target
    mkdir -p w/b w/o w/t && for d in b o; do git show 2bd378ed1b:ruff.toml > w/$d/ruff.toml; done
    # write stage 1, 2 and 3 of your file to w/b/<path>, w/o/<path>, w/t/<path>  (git show :1:<path> ...)
    (cd w/b && ruff check --fix --exit-zero --no-cache .) ; (cd w/o && ruff check --fix --exit-zero --no-cache .)
    git merge-file --diff3 --diff-algorithm=histogram w/o/<path> w/b/<path> w/t/<path>

Measured over the 408 conflicted Python files: 1,326 hunks become 1,010, and 79 files have none left. In those 79, every function and class that only one side added survives and the file compiles. **This is optional and is not a verdict on the file.** A zero-hunk result is only as good as a clean git merge, so the checks below still apply. Keep the paths, because the config has per-file rules. Do not use `--unsafe-fixes`. Say in your ledger which files you did this way. Per-file counts are in the manifest as `hunks_after_lint_normalising`.

## Per-file checks before you push

1. No conflict markers left.
2. Python compiles. JSON, YAML and TOML parse.
3. Compare function names against both sides. Every fork-only and upstream-only name is present or explained in your ledger.
4. For each registry feature your lane lists, name it in the ledger and say how it survived.
5. No test suites on the lane cards unless the card says so.

## Rulings already made (carried from slice 1, do not ask again)

1. Desktop subtree: upstream's, wholesale. Desktop CI on the fork stays off.
2. Optional upstream features stay off. A fault they cause is fixed and reported in one line.
3. honcho, openviking, supermemory and the bundled tirith scanner: upstream's deletions accepted.
4. Home Assistant: upstream's catalog plugin.
5. mem0: the fork provider stays whole.
6. Phone numbers pass unmasked on the memory hand-off. Keys stay masked.
7. Config defaults: the fork keeps restart drain (180), `compression.hygiene_hard_message_limit` (400), `compression.hygiene_timeout_seconds` (None), the curator ages (60 and 120), the delegation iteration cap, `goals.max_turns` 20 and `plugins.auto_apply` off. Upstream's default is taken for the prompt cache lifetime.
8. Kanban: the database pin outranks an explicit board. Goal mode retries an unreachable judge, then blocks. The board table offers only moves the fork server accepts.
9. Gateway: a fallback with the same model name keeps the cached agent.
10. Background review: a profile's own skills follow upstream; manifest-listed and shared skills outside the curator scope refuse the write.
11. The two-second stale-result grace stays out of the fork's hang path.
12. The turn lease lives on while the state database is locked and a lock-free read still names this holder.
13. CI: the review-label gate stays (`scripts/ci/emit_review_status.py`). Upgrade shards start on a pull request only for the fork's narrow path list, with the off switch. Upstream's code-health job must not block.
14. Signed thinking on direct Anthropic, Sonnet 5.5 with reasoning off (`between_tools`), and screenshot routing for a model not known to accept images: upstream's.
15. Upstream's `solstice` provider stays out. The fork's google-ai-ultra plugin answers to both names.
16. Gateway service-definition ownership takes upstream's shape (#135340).
17. Lint: the fork's rules stay for fork-only files. No mass reformat inside the merge.
18. The send tool listed in the fork's `messaging` toolset is deliberately not a model tool. That entry may go.
19. Footer command, when a slice meets that handler: upstream's handler plus the fork's one-line rule not to write when nothing changes.
20. Upstream release tags are pushed to the fork when the slice lands. For this slice that is every stable tag from v0.21.7 to v0.23.0.

## Three things slice 1 taught

1. **Name the card in the commit subject.** See above.
2. **Generated files are regenerated at assembly, never merged by hand.** Lane 00 took upstream's copies, so they lack the fork's fields until then. The assembler runs:

       python scripts/gen_gateway_contracts.py
       python scripts/build_model_catalog.py
       python scripts/dump_desktop_slash_registry.py
       uv lock (then uv lock --check)
       npm install --package-lock-only in website/ after website/package.json is resolved
       HERMES_UPDATE_WIRE_SNAPSHOT=1 python -m pytest tests/agent/transports/test_provider_wire_snapshot.py (then read the diff)

3. **Fork names vanish from `toolsets.py` and the split kanban modules with no conflict.** I checked this in the staged tree, before any lane work:
   - No fork-only function, class or module-level name is missing from the whole tree. Conflict markers still hold both sides, so this only proves that git itself dropped nothing.
   - `toolsets.py`: nothing is missing yet. These names exist only on the fork and disappear if a lane takes upstream's side: core tools `skill_search`, `browser_lease_release`, `mem0_remember`, `session_model`, `kanban_attachment_read`; toolsets `messaging`, `moa`, `session_model`, `file_read`, `skills_read`. Of these, `skill_search` and `browser_lease_release` sit inside the conflict hunk.
   - Kanban split: nothing is missing yet. The fork edits at risk are the ones in the table below for lane 19: six `_ctx_*` functions now live in `hermes_cli/kanban_db_context.py`, and `_rotate_worker_log` in `hermes_cli/kanban_worker_log.py`.
   - Prove these names from the registry at runtime on the assembled tree, not by search.

## Broken by the merge with no conflict

These files merged cleanly and still use names that upstream deleted. I found them by a static import check of the staged tree; it cannot read files that still hold markers, so run it again at assembly.

| Name that no longer exists | Source files still using it | Test files |
|---|---|---|
| `tools.browser_tool_cdp` | tools/browser_cdp_tool.py, tools/browser_use_target.py, tools/rail_preflight.py | 5 |
| `hermes_cli.copilot_auth` | hermes_cli/git_credentials.py, tools/skills_hub_github.py | 0 |
| `tools.browser_tool_cloud` | tools/rail_preflight.py | 1 |
| `tools.browser_use_cli.is_browser_use_cli_mode` | tools/browser_use_target.py | 0 |
| `agent.agent_init.query_ollama_num_ctx` | none | 2 |
| `tools.browser_camofox` | none | 2 |
| `tools.browser_tool_lifecycle` | none | 5 |
| `tools.browser_tool_session` | none | 12 |
| `tools.browser_tool_vision` | none | 1 |
| `plugins.observability.langfuse` | none | 2 |
| `cron.bot_chat_delivery` | none | 1 |
| `gateway.platforms.yuanbao` | none | 3 |
| `gateway.browser_control_artifacts` | none | 1 |
| `gateway.platforms.weixin` | none | 2 |
| `tools.browser_tool_install._chromium_installed` | none | 1 |
| `tools.browser_tool_install._find_agent_browser` | none | 1 |
| `tui_gateway.server._load_enabled_toolsets` | none | 2 |
| `tui_gateway.server._load_reasoning_config` | none | 2 |
| `tui_gateway.server._load_service_tier` | none | 2 |
| `tui_gateway.server._load_tool_progress_mode` | none | 2 |
| `tui_gateway.server._load_disabled_toolsets` | none | 1 |

`hermes_cli.copilot_auth` is the serious one: `gh_is_shim_fronted` lives in a file upstream deleted, and git credentials and the skills hub both import it when they look up a GitHub token. Lane 01 gives it a new home.

## Fork code that upstream moved out of a conflicted file

This is the easiest way to lose fork work. The fork changed these 137 functions or tables, and upstream moved or deleted them. Taking upstream's side of the conflict looks right and silently drops the fork change. Compare `git diff 818c13be1dc4 387f58d33da3 -- <old file>` and carry the change into the new file. 83 have a home with the same name. The others need a search or were deleted.

| Function (fork-modified) | Conflicted file it left | Where upstream has it now | Lane |
|---|---|---|---|
| `CopilotACPClient._run_prompt` | agent/copilot_acp_client.py | agent/acp_client.py::ACPClient._run_prompt | 01 |
| `_probe_gh_cli_token` | hermes_cli/copilot_auth.py | nothing by that name. Last upstream commit touching the name: 2e30ce41c9 refactor(copilot): move credential logic behind generic ProviderProfile seams | 01 |
| `EventBridge._poll_once` | mcp_serve.py | nothing by that name. Last upstream commit touching the name: e3a962d087 refactor(mcp): Hermes as an MCP server leaves core for the mcp-serve plugin | 01 |
| `_canonical_usage_and_cost` | plugins/observability/langfuse/__init__.py | nothing by that name. Last upstream commit touching the name: cdf5732af6 refactor: move Langfuse out of core into the langfuse catalog plugin | 01 |
| `_usage_and_cost` | plugins/observability/langfuse/__init__.py | nothing by that name. Last upstream commit touching the name: cdf5732af6 refactor: move Langfuse out of core into the langfuse catalog plugin | 01 |
| `on_post_llm_call` | plugins/observability/langfuse/__init__.py | nothing by that name. Last upstream commit touching the name: cdf5732af6 refactor: move Langfuse out of core into the langfuse catalog plugin | 01 |
| `APPLY_LAYOUT_SCHEMA` | tools/apply_layout_tool.py | nothing by that name. Last upstream commit touching the name: 72e7085e9e feat: set_theme replaces apply_layout and reports what the desktop applied | 01 |
| `START_CHAT_SCHEMA` | tools/start_chat_tool.py | nothing by that name. Last upstream commit touching the name: ba6cf55b22 refactor: delete the setup_choose and start_chat tools | 01 |
| `is_camofox_mode` | tools/browser_camofox.py | nothing by that name. Last upstream commit touching the name: 68500d9ff9 refactor(browser)!: delete the built-in browser_* tools, agent-browser and bundled Camofox | 02 |
| `camofox_vision` | tools/browser_camofox.py | nothing by that name. Last upstream commit touching the name: 68500d9ff9 refactor(browser)!: delete the built-in browser_* tools, agent-browser and bundled Camofox | 02 |
| `BROWSER_TOOL_SCHEMAS` | tools/browser_tool.py | nothing by that name. Last upstream commit touching the name: 68500d9ff9 refactor(browser)!: delete the built-in browser_* tools, agent-browser and bundled Camofox | 02 |
| `browser_navigate` | tools/browser_tool.py | nothing by that name. Last upstream commit touching the name: 68500d9ff9 refactor(browser)!: delete the built-in browser_* tools, agent-browser and bundled Camofox | 02 |
| `browser_vision` | tools/browser_tool.py | nothing by that name. Last upstream commit touching the name: 68500d9ff9 refactor(browser)!: delete the built-in browser_* tools, agent-browser and bundled Camofox | 02 |
| `_fallback_call` | tools/browser_tool.py | nothing by that name. Last upstream commit touching the name: 68500d9ff9 refactor(browser)!: delete the built-in browser_* tools, agent-browser and bundled Camofox | 02 |
| `_resolve_cdp_override` | tools/browser_tool_cdp.py | nothing by that name. Similar body: tools/browser_session_cdp.py::resolve_cdp_override (0.82). Last upstream commit touching the name: 68500d9ff9 refactor(browser)!: delete the built-in browser_* tools, agent-browser and bundled Camofox | 02 |
| `_get_cdp_override_raw` | tools/browser_tool_cdp.py | nothing by that name. Last upstream commit touching the name: 68500d9ff9 refactor(browser)!: delete the built-in browser_* tools, agent-browser and bundled Camofox | 02 |
| `_ensure_cdp_supervisor` | tools/browser_tool_cdp.py | nothing by that name. Last upstream commit touching the name: 68500d9ff9 refactor(browser)!: delete the built-in browser_* tools, agent-browser and bundled Camofox | 02 |
| `_cleanup_single_browser_session` | tools/browser_tool_lifecycle.py | nothing by that name. Last upstream commit touching the name: 68500d9ff9 refactor(browser)!: delete the built-in browser_* tools, agent-browser and bundled Camofox | 02 |
| `_real_profile_cdp` | tools/browser_tool_real_profile.py | nothing by that name. Last upstream commit touching the name: 68500d9ff9 refactor(browser)!: delete the built-in browser_* tools, agent-browser and bundled Camofox | 02 |
| `_create_cdp_session` | tools/browser_tool_session.py | nothing by that name. Last upstream commit touching the name: 68500d9ff9 refactor(browser)!: delete the built-in browser_* tools, agent-browser and bundled Camofox | 02 |
| `_sandbox_socket_dir` | tools/browser_tool_session.py | nothing by that name. Last upstream commit touching the name: 68500d9ff9 refactor(browser)!: delete the built-in browser_* tools, agent-browser and bundled Camofox | 02 |
| `sandbox_screenshot_path` | tools/browser_tool_session.py | nothing by that name. Last upstream commit touching the name: 68500d9ff9 refactor(browser)!: delete the built-in browser_* tools, agent-browser and bundled Camofox | 02 |
| `_sandbox_wrap` | tools/browser_tool_session.py | nothing by that name. Last upstream commit touching the name: 68500d9ff9 refactor(browser)!: delete the built-in browser_* tools, agent-browser and bundled Camofox | 02 |
| `_browser_command_preflight` | tools/browser_tool_session.py | nothing by that name. Last upstream commit touching the name: 68500d9ff9 refactor(browser)!: delete the built-in browser_* tools, agent-browser and bundled Camofox | 02 |
| `_spawn_and_collect` | tools/browser_tool_session.py | nothing by that name. Last upstream commit touching the name: 68500d9ff9 refactor(browser)!: delete the built-in browser_* tools, agent-browser and bundled Camofox | 02 |
| `_run_browser_command` | tools/browser_tool_session.py | nothing by that name. Last upstream commit touching the name: 68500d9ff9 refactor(browser)!: delete the built-in browser_* tools, agent-browser and bundled Camofox | 02 |
| `BROWSER_VAULT_LIST_SCHEMA` | tools/browser_vault_tool.py | nothing by that name. Last upstream commit touching the name: 3bf97898ac perf(prompt): fixed prefix back under the post-diet size (-2.1k tokens per request) | 02 |
| `BROWSER_VAULT_FILL_SCHEMA` | tools/browser_vault_tool.py | nothing by that name. Last upstream commit touching the name: 3bf97898ac perf(prompt): fixed prefix back under the post-diet size (-2.1k tokens per request) | 02 |
| `BROWSER_VAULT_SAVE_LOGIN_SCHEMA` | tools/browser_vault_tool.py | nothing by that name. Last upstream commit touching the name: 3bf97898ac perf(prompt): fixed prefix back under the post-diet size (-2.1k tokens per request) | 02 |
| `BROWSER_VAULT_ENTER_CODE_SCHEMA` | tools/browser_vault_tool.py | nothing by that name. Last upstream commit touching the name: 3bf97898ac perf(prompt): fixed prefix back under the post-diet size (-2.1k tokens per request) | 02 |
| `TurnRunner.progress_callback` | gateway/run_turn_runner.py | gateway/run_turn_progress.py::GatewayTurnProgressMixin.progress_callback | 03 |
| `TurnRunner._progress_subagent_notice` | gateway/run_turn_runner.py | gateway/run_turn_progress.py::GatewayTurnProgressMixin._progress_subagent_notice | 03 |
| `TurnRunner._progress_edit_state` | gateway/run_turn_runner.py | gateway/run_turn_progress.py::GatewayTurnProgressMixin._progress_edit_state | 03 |
| `TurnRunner._roll_progress_overflow_if_needed` | gateway/run_turn_runner.py | gateway/run_turn_progress.py::GatewayTurnProgressMixin._roll_progress_overflow_if_needed | 03 |
| `TurnRunner._reset_progress_bubble` | gateway/run_turn_runner.py | gateway/run_turn_progress.py::GatewayTurnProgressMixin._reset_progress_bubble | 03 |
| `TurnRunner._progress_absorb` | gateway/run_turn_runner.py | gateway/run_turn_progress.py::GatewayTurnProgressMixin._progress_absorb | 03 |
| `TurnRunner._drain_progress_on_cancel` | gateway/run_turn_runner.py | gateway/run_turn_progress.py::GatewayTurnProgressMixin._drain_progress_on_cancel | 03 |
| `TurnRunner._progress_send_or_edit` | gateway/run_turn_runner.py | gateway/run_turn_progress.py::GatewayTurnProgressMixin._progress_send_or_edit | 03 |
| `TurnRunner.send_progress_messages` | gateway/run_turn_runner.py | gateway/run_turn_progress.py::GatewayTurnProgressMixin.send_progress_messages | 03 |
| `TurnRunner.native_tool_start_callback` | gateway/run_turn_runner.py | gateway/run_turn_progress.py::GatewayTurnProgressMixin.native_tool_start_callback | 03 |
| `TurnRunner._status_live` | gateway/run_turn_runner.py | gateway/run_turn_progress.py::GatewayTurnProgressMixin._status_live | 03 |
| `TurnRunner._send_status_text` | gateway/run_turn_runner.py | gateway/run_turn_progress.py::GatewayTurnProgressMixin._send_status_text | 03 |
| `TurnRunner._status_callback_sync` | gateway/run_turn_runner.py | gateway/run_turn_progress.py::GatewayTurnProgressMixin._status_callback_sync | 03 |
| `TurnRunner._build_fresh_agent` | gateway/run_turn_runner.py | gateway/session_execution.py::GatewaySessionAgentMixin._build_fresh_agent | 03 |
| `GatewaySlashCommandsMixin._hm_cmd_initiate_setup` | gateway/slash_commands.py | nothing by that name. Last upstream commit touching the name: 25bf722063 refactor: remove the /initiate-setup slash command | 03 |
| `GatewayTurnMixin._resolve_session_agent_runtime` | gateway/run_turn.py | gateway/run_turn_prepare.py::GatewayTurnPrepareMixin._resolve_session_agent_runtime | 04 |
| `GatewayTurnMixin._resolve_turn_agent_config` | gateway/run_turn.py | gateway/run_turn_prepare.py::GatewayTurnPrepareMixin._resolve_turn_agent_config | 04 |
| `GatewayTurnMixin._is_intentional_silence` | gateway/run_turn.py | gateway/run_turn_persistence.py::GatewayTurnPersistenceMixin._is_intentional_silence | 04 |
| `GatewayTurnMixin._hmwa_resolve_session` | gateway/run_turn.py | gateway/run_turn_prepare.py::GatewayTurnPrepareMixin._hmwa_resolve_session | 04 |
| `GatewayTurnMixin._hmwa_hygiene_read_config` | gateway/run_turn.py | gateway/run_turn_hygiene.py::GatewayTurnHygieneMixin._hmwa_hygiene_read_config | 04 |
| `GatewayTurnMixin._hmwa_hygiene_settings` | gateway/run_turn.py | gateway/run_turn_hygiene.py::GatewayTurnHygieneMixin._hmwa_hygiene_settings | 04 |
| `GatewayTurnMixin._hmwa_hygiene_plan` | gateway/run_turn.py | gateway/run_turn_hygiene.py::GatewayTurnHygieneMixin._hmwa_hygiene_plan | 04 |
| `GatewayTurnMixin._hmwa_hygiene_on_timeout` | gateway/run_turn.py | gateway/run_turn_hygiene.py::GatewayTurnHygieneMixin._hmwa_hygiene_on_timeout | 04 |
| `GatewayTurnMixin._hmwa_hygiene_apply_result` | gateway/run_turn.py | gateway/run_turn_hygiene.py::GatewayTurnHygieneMixin._hmwa_hygiene_apply_result | 04 |
| `GatewayTurnMixin._hmwa_hygiene_build_agent` | gateway/run_turn.py | gateway/run_turn_hygiene.py::GatewayTurnHygieneMixin._hmwa_hygiene_build_agent | 04 |
| `GatewayTurnMixin._hmwa_hygiene_detached_attempt` | gateway/run_turn.py | gateway/run_turn_hygiene.py::GatewayTurnHygieneMixin._hmwa_hygiene_detached_attempt | 04 |
| `GatewayTurnMixin._hmwa_apply_message_timestamp` | gateway/run_turn.py | gateway/run_turn_prepare.py::GatewayTurnPrepareMixin._hmwa_apply_message_timestamp | 04 |
| `GatewayTurnMixin._hmwa_shape_agent_response` | gateway/run_turn.py | gateway/run_turn_persistence.py::GatewayTurnPersistenceMixin._hmwa_shape_agent_response | 04 |
| `GatewayTurnMixin._hmwa_prepend_reasoning` | gateway/run_turn.py | gateway/run_turn_persistence.py::GatewayTurnPersistenceMixin._hmwa_prepend_reasoning | 04 |
| `GatewayTurnMixin._hmwa_runtime_footer_line` | gateway/run_turn.py | gateway/run_turn_persistence.py::GatewayTurnPersistenceMixin._hmwa_runtime_footer_line | 04 |
| `GatewayTurnMixin._hmwa_classify_turn_failure` | gateway/run_turn.py | gateway/run_turn_persistence.py::GatewayTurnPersistenceMixin._hmwa_classify_turn_failure | 04 |
| `GatewayTurnMixin._hmwa_user_transcript_entry` | gateway/run_turn.py | gateway/run_turn_persistence.py::GatewayTurnPersistenceMixin._hmwa_user_transcript_entry | 04 |
| `GatewayTurnMixin._hmwa_persist_turn_transcript` | gateway/run_turn.py | gateway/run_turn_persistence.py::GatewayTurnPersistenceMixin._hmwa_persist_turn_transcript | 04 |
| `GatewayTurnMixin._hmwa_deliver_turn_response` | gateway/run_turn.py | gateway/run_turn_persistence.py::GatewayTurnPersistenceMixin._hmwa_deliver_turn_response | 04 |
| `GatewayTurnMixin._hmwa_agent_error_reply` | gateway/run_turn.py | gateway/run_turn_persistence.py::GatewayTurnPersistenceMixin._hmwa_agent_error_reply | 04 |
| `GatewayTurnMixin._hmwa_discard_stale_result` | gateway/run_turn.py | gateway/run_turn_persistence.py::GatewayTurnPersistenceMixin._hmwa_discard_stale_result | 04 |
| `GatewayTurnMixin._hmwa_prepare_turn` | gateway/run_turn.py | gateway/run_turn_prepare.py::GatewayTurnPrepareMixin._hmwa_prepare_turn | 04 |
| `GatewayTurnMixin._run_background_task_inner` | gateway/run_turn.py | gateway/run_background.py::GatewayBackgroundMixin._run_background_task_inner | 04 |
| `_lifespan` | hermes_cli/web_server.py | nothing by that name. Similar body: hermes_cli/web_server_app.py::standalone_lifespan (0.89). No commit found by search | 06 |
| `_SlashWorker.run` | tui_gateway/server.py | tui_gateway/slash_worker_client.py | 06 |
| `_start_agent_build` | tui_gateway/server.py | tui_gateway/session_registry.py | 06 |
| `_make_agent` | tui_gateway/server.py | tui_gateway/agent_factory.py | 06 |
| `_init_session` | tui_gateway/server.py | tui_gateway/session_registry.py | 06 |
| `_lazy_resume_info` | tui_gateway/server.py | tui_gateway/session_registry.py | 06 |
| `_session_live_item` | tui_gateway/server.py | tui_gateway/session_registry.py | 06 |
| `_fallback_session_info` | tui_gateway/server.py | tui_gateway/session_registry.py | 06 |
| `_spawn_death_supervisor` | tools/mcp_tool.py | nothing by that name. Last upstream commit touching the name: d66b9cd9ce refactor(process): one owner-death supervisor per Hermes process, in sh, owned by process_identity | 07 |
| `_skill_search_dirs` | tools/skills_tool.py | nothing by that name. Similar body: tools/skills_tool.py::skill_search_dirs (0.83). Last upstream commit touching the name: 93fafc4d6f feat(plugins): public names for the skills tool's discovery and lookup helpers | 07 |
| `_find_all_skills` | tools/skills_tool.py | nothing by that name. Similar body: tools/skills_tool.py::find_all_skills (0.77). Last upstream commit touching the name: 93fafc4d6f feat(plugins): public names for the skills tool's discovery and lookup helpers | 07 |
| `_locate_skill` | tools/skills_tool.py | nothing by that name. Similar body: tools/skills_tool.py::locate_skill (0.98). Last upstream commit touching the name: 93fafc4d6f feat(plugins): public names for the skills tool's discovery and lookup helpers | 07 |
| `_disk_usage_cache` | tools/terminal_tool_lifecycle.py | nothing by that name. Last upstream commit touching the name: d99af4187b refactor: move the Singularity terminal backend out of core into the singularity catalog plugin | 08 |
| `GatewayRunner._init_runtime_settings` | gateway/run.py | gateway/run_runtime_init.py::GatewayRuntimeInitMixin._init_runtime_settings | 09 |
| `GatewayRunner._init_session_store` | gateway/run.py | gateway/run_runtime_init.py::GatewayRuntimeInitMixin._init_session_store | 09 |
| `GatewayRunner._init_lifecycle_state` | gateway/run.py | gateway/run_runtime_init.py::GatewayRuntimeInitMixin._init_lifecycle_state | 09 |
| `GatewayRunner._init_runtime_caches` | gateway/run.py | gateway/run_runtime_init.py::GatewayRuntimeInitMixin._init_runtime_caches | 09 |
| `GatewayRunner._persist_active_agents` | gateway/run.py | gateway/run_agent_cache.py::GatewayAgentCacheMixin._persist_active_agents | 09 |
| `_start_gateway_replace_existing_instance` | gateway/run.py | gateway/run_bootstrap.py | 09 |
| `_start_gateway_configure_logging` | gateway/run.py | gateway/run_bootstrap.py | 09 |
| `_start_gateway_make_shutdown_signal_handler` | gateway/run.py | gateway/run_bootstrap.py | 09 |
| `_start_gateway_start_control_socket` | gateway/run.py | gateway/run_bootstrap.py | 09 |
| `_start_gateway_start_cron_and_housekeeping` | gateway/run.py | gateway/run_bootstrap.py | 09 |
| `GatewayAdapterLifecycleMixin._run_secondary_profile_reconnect` | gateway/run_adapters.py | gateway/run_adapters_recovery.py::GatewaySecondaryReconnectMixin._run_secondary_profile_reconnect | 09 |
| `_copilot_model_list` | hermes_cli/model_setup_flows.py | nothing by that name. Last upstream commit touching the name: 9b6a9b353a refactor(providers): profile-owned setup and Desktop device-code login seams; Copilot setup moves i | 10 |
| `_model_flow_copilot` | hermes_cli/model_setup_flows.py | nothing by that name. Last upstream commit touching the name: 9b6a9b353a refactor(providers): profile-owned setup and Desktop device-code login seams; Copilot setup moves i | 10 |
| `_model_flow_copilot_acp` | hermes_cli/model_setup_flows.py | nothing by that name. Last upstream commit touching the name: 9b6a9b353a refactor(providers): profile-owned setup and Desktop device-code login seams; Copilot setup moves i | 10 |
| `update_provider_cache_entry` | hermes_cli/models.py | nothing by that name. Last upstream commit touching the name: 619b6b7a84 fix(models): provider catalog cache writes re-read under a lock | 10 |
| `_github_model_catalog_cache_time` | hermes_cli/models.py | nothing by that name. Last upstream commit touching the name: 35ac640464 refactor(providers): move the Copilot catalog into the copilot plugins behind generic catalog hooks | 10 |
| `_COPILOT_MODEL_ALIASES` | hermes_cli/models_catalog_static.py | nothing by that name. Last upstream commit touching the name: 35ac640464 refactor(providers): move the Copilot catalog into the copilot plugins behind generic catalog hooks | 10 |
| `GatewayInboundMixin._hm_pre_gateway_dispatch_hook` | gateway/run_inbound.py | gateway/run_inbound_hooks.py::GatewayInboundHooksMixin._hm_pre_gateway_dispatch_hook | 11 |
| `GatewayInboundMixin._hm_dispatch_quick_and_plugin_commands` | gateway/run_inbound.py | gateway/run_inbound_hooks.py::GatewayInboundHooksMixin._hm_dispatch_quick_and_plugin_commands | 11 |
| `GatewayInboundMixin._untranscribed_audio_note` | gateway/run_inbound.py | gateway/run_inbound_transcription.py::GatewayInboundTranscriptionMixin._untranscribed_audio_note | 11 |
| `GatewayInboundMixin._transcribe_one_clip` | gateway/run_inbound.py | gateway/run_inbound_transcription.py::GatewayInboundTranscriptionMixin._transcribe_one_clip | 11 |
| `GatewayInboundMixin._enrich_message_with_transcription` | gateway/run_inbound.py | gateway/run_inbound_transcription.py::GatewayInboundTranscriptionMixin._enrich_message_with_transcription | 11 |
| `GatewayInboundMixin._transcribe_pending_audio_event_once` | gateway/run_inbound.py | gateway/run_inbound_transcription.py::GatewayInboundTranscriptionMixin._transcribe_pending_audio_event_once | 11 |
| `GatewayInboundMixin._echo_pending_stt_transcripts_once` | gateway/run_inbound.py | gateway/run_inbound_transcription.py::GatewayInboundTranscriptionMixin._echo_pending_stt_transcripts_once | 11 |
| `GatewayInboundMixin._transcribe_and_echo_pending_voice` | gateway/run_inbound.py | gateway/run_inbound_transcription.py::GatewayInboundTranscriptionMixin._transcribe_and_echo_pending_voice | 11 |
| `GatewayNotificationsMixin._resolve_async_delegation_session` | gateway/run_notifications.py | gateway/run_notifications_ownership.py::GatewayNotificationOwnershipMixin._resolve_async_delegation_session | 11 |
| `GatewayNotificationsMixin._send_update_notification` | gateway/run_notifications.py | gateway/run_notifications_update.py::GatewayUpdateNotificationsMixin._send_update_notification | 11 |
| `_sync_agent_to_session` | hermes_cli/cli_commands_mixin.py | hermes_cli/cli_session_switch.py | 12 |
| `_TRANSIENT_PROVIDER_REASONS` | hermes_cli/cli_single_query.py | nothing by that name. Last upstream commit touching the name: 1f7cb4f871 fix(health): clear F811/F841/ASYNC240 and the handle_ws/backup CC growth | 12 |
| `CORE_DECLARED_ENV_NAMES` | hermes_cli/config.py | nothing by that name. No commit found by search | 12 |
| `_whatsapp` | gateway/config_env.py | nothing by that name. Last upstream commit touching the name: 3c3f85a0d0 refactor(gateway): plugin platforms declare their env->config rows on PlatformEntry | 13 |
| `_ENV_STEPS` | gateway/config_env.py | nothing by that name. Last upstream commit touching the name: 3c3f85a0d0 refactor(gateway): plugin platforms declare their env->config rows on PlatformEntry | 13 |
| `_ctx_header` | hermes_cli/kanban_db.py | hermes_cli/kanban_db_context.py | 19 |
| `_ctx_attachments` | hermes_cli/kanban_db.py | hermes_cli/kanban_db_context.py | 19 |
| `_ctx_prior_attempts` | hermes_cli/kanban_db.py | hermes_cli/kanban_db_context.py | 19 |
| `_ctx_parent_results` | hermes_cli/kanban_db.py | hermes_cli/kanban_db_context.py | 19 |
| `_ctx_role_history` | hermes_cli/kanban_db.py | hermes_cli/kanban_db_context.py | 19 |
| `_ctx_comments` | hermes_cli/kanban_db.py | hermes_cli/kanban_db_context.py | 19 |
| `_rotate_worker_log` | hermes_cli/kanban_db_dispatch.py | nothing by that name. Similar body: hermes_cli/kanban_worker_log.py::rotate_worker_log (0.97). Last upstream commit touching the name: e3f75a0025 refactor(kanban): worker-log rotation and _relative_age move to topical siblings | 19 |
| `_propagate_module_import_root` | hermes_cli/kanban_db_dispatch.py | nothing by that name. Last upstream commit touching the name: 54f60dfb46 test(kanban): pin the install root on the owner-submit worker for every resolved argv | 19 |
| `_warn_memory_provider_unavailable` | agent/agent_init.py | agent/agent_init_memory_provider.py | 20 |
| `_build_codex_gpt5_autoraise_notice` | agent/agent_init.py | agent/agent_init_compression_notice.py | 20 |
| `_snapshot_primary_runtime` | agent/agent_init.py | agent/primary_runtime_snapshot.py | 20 |
| `ClientLifecycleMixin._apply_copilot_token` | agent/client_lifecycle.py | nothing by that name. Last upstream commit touching the name: 2e30ce41c9 refactor(copilot): move credential logic behind generic ProviderProfile seams | 20 |
| `ClientLifecycleMixin._try_refresh_copilot_client_credentials` | agent/client_lifecycle.py | nothing by that name. Last upstream commit touching the name: 2e30ce41c9 refactor(copilot): move credential logic behind generic ProviderProfile seams | 20 |
| `restore_cron_prompt_fields_if_degraded` | hermes_cli/backup.py | hermes_cli/backup_cron_prompts.py | 21 |
| `SessionMessagesMixin.append_delegation_delivery` | hermes_state_messages.py | hermes_state_detached_results.py::SessionDetachedResultsMixin.append_delegation_delivery | 21 |
| `SessionMessagesMixin.set_message_api_content` | hermes_state_messages.py | hermes_state_api_content.py::SessionApiContentMixin.set_message_api_content | 21 |
| `_write_missed_oneshot_diagnostic` | cron/jobs.py | nothing by that name. Similar body: cron/jobs_oneshot_diagnostics.py::write_missed (0.75). Last upstream commit touching the name: f656543e03 fix(cron): a manual run is an extra fire, never the scheduled one | 22 |
| `_retire_expired_oneshot` | cron/jobs.py | nothing by that name. Last upstream commit touching the name: ee394bd921 feat(cron): a stopped or removed run books 'cancelled'; each job picks its missed-run policy | 22 |
| `_finish_interrupted_run` | cron/scheduler.py | nothing by that name. Last upstream commit touching the name: a65200e3aa fix(cron): reconcile durable receipts through terminal bookkeeping | 22 |
| `_finish_completed_run` | cron/scheduler.py | nothing by that name. Last upstream commit touching the name: ee2a175608 refactor(cron): move completed-run bookkeeping to scheduler_bookkeeping | 22 |
| `resolve_context_compression_timeouts` | agent/conversation_compression.py | agent/conversation_compression_deadline.py | 23 |
| `_compress_context_via_codex_app_server` | agent/conversation_compression.py | agent/conversation_compression_codex.py | 23 |
| `_INTERNAL_NOTE_RE` | agent/memory_manager.py | agent/memory_context.py | 23 |
| `build_memory_context_block` | agent/memory_manager.py | agent/memory_context.py | 23 |

The scan covers non-test Python functions and module-level tables that existed at the merge-base. It does not see fork-added functions whose callers moved, or code moved from inside a function. One row crosses lanes: `_persist_active_agents` goes from lane 09 to a file owned by lane 03. Lane 09 writes a FOLLOWUP for it.

## Known traps in this slice

1. **Browser tools (lane 02).** Upstream deletes the built-in `browser_*` tools and bundled Camofox (68500d9ff9, first in v0.22.6). `browser_exec` and one `browser_vault` tool replace them. The fork's identity leases, vault target checks and card masking are built on the deleted modules. Wait for operator decision 1.
2. **ruff.toml.** Upstream adds this file and git takes it without a conflict. ruff ignores `[tool.ruff]` in `pyproject.toml` when a `ruff.toml` exists, so the fork's rule list stops applying and upstream's stricter one covers everything. Lane 16 records what `pyproject.toml` loses; the assembler adds the exemptions for fork-only files (ruling 17).
3. **Runner labels.** Upstream moved its CI to Blacksmith (91fae5f8cb, first in v0.22.3). The staged workflow files hold 98 `runs-on: blacksmith-*` lines, many in files that merged with no conflict. All must go back to the fork's runner variables.
4. **New workflows that arrive with no conflict:** blob-size-check, catalog-tests, docs-search-monitor, prompt-surface-diff, remote-backends, windows-desktop-attach-e2e. None may block or start on every pull request on the fork without a ruling.
5. **Memory calls that name no profile.** Upstream refuses them on a gateway that serves several profiles (419e6627aa). The fork ported only half of that change. Lane 23 checks every fork caller.
6. **Config version 52.** Step 51 drops `cron.bot_chat_delivery_timeout_seconds`. Step 52 drops `browser.backend` and `browser.extension_control` and moves `AGENT_BROWSER_*` out of `.env`.
7. **Defaults that change with no migration:** `sessions.auto_prune` True to False; new and active: `delegation.gateway_mode` auto, `terminal.process_wait_auto_notify` True, `worktrees.archive_dirty` True with 30 days retention, `runtime.malloc_arena_max` 4, `sessions.orphan_end_grace_s` 300. The worktree and delegation ones touch how kanban workers run. Lanes 19 and 15 say what each does to the fork's own rules.
8. **Locale keys that no longer exist:** `gateway.initiate_setup.ack` and `gateway.status.free_tier` are still called in `gateway/slash_commands.py`; `gateway/slash_commands_status.py` line 306 also calls the second one. A missing key prints its own name in the chat.
9. **Startup tips.** The fork-only tip is still t378. The numbering has no gap.
10. **Platform adapters moved in the tree:** signal, bluebubbles, qqbot, weixin, yuanbao and whatsapp_cloud left `gateway/platforms/` for `plugins/platforms/`. Git followed the moves and the fork's write lane is in the new weixin file, but five fork test files import the old paths (lane 13).
11. **Lockfiles.** `pm/lock.json` and the root `package-lock.json` merged without a conflict. That does not prove they are consistent.

## Operator decisions wanted

1. **Browser.** Follow upstream and rebuild the fork's lease, vault and masking rules on `browser_exec` (proposed, because keeping the old tools means carrying about ten deleted modules through every later slice), or keep the fork's `browser_*` tools for now. Measured on the Studio: 23 of 30 profile configs name the browser toolset, and the current agent log shows `browser_navigate`, `browser_console`, `browser_click` and others in use. Lane 02 waits for this.
2. **Spotify.** Upstream moved it to a catalog plugin (71704ffb49) and git deletes the bundled copy with no conflict. 23 of 30 configs name the toolset and the env files hold Spotify settings. The current Studio logs show no Spotify tool call. Proposed: take the catalog plugin and install it before the first start, as with Home Assistant.
3. **Copilot, Langfuse, the MCP server, holographic memory, Singularity, OpenClaw import:** accept the deletions (proposed). No Studio config names Copilot, Langfuse, holographic or Singularity, and no MCP server process was running. Off-Studio hosts were not read.
4. **Lint normalising.** Allow lanes to use the recipe above (proposed), or forbid it.

## Registry features touched in this slice

Lifecycle in brackets. C = conflicted files, B = files changed by both sides that merged without a conflict, GONE = files of the row that upstream deleted or moved. File names are in the manifest.

- row 0 [upstream-intended] C2 B1: Discord typing cadence, owner-matched stop and in-flight refresh survive adapter replacement without a tool-progress event
- row 1 [fork-permanent] C25 B4: wake headers name their kind from producer metadata: '🔔 kanban wake · review · t_X', '🔔 goal wake · check-in 1/3', loop/delegation/process/restart/watcher/heartbeat/webhook; the card id comes only from card_id metadata, never the wake text
- row 2 [upstream-intended] C5 B2: delegated process completion preserves human route and execution ownership
- row 3 [upstream-intended] C20 B5: chat model pins and cross-session reply mismatch announcements
- row 4 [absorbed] C1 B2: cron-subagent approval gate reads ContextVar not raw env
- row 5 [fork-permanent] C12 B3: systemd restart exits 0, darwin/launchd exits 75
- row 6 [upstream-intended] C12 B3: hygiene compaction announces in-chat on success
- row 7 [fork-permanent] C1 B1: messaging + moa toolsets present
- row 8 [absorbed] C1 B1: telegram polling never drops pending updates on recovery
- row 9 [upstream-intended] C0 B0: cron scheduler per-job reasoning and script timeout helpers
- row 11 [upstream-intended] C0 B0: gateway restart failure count entry codec
- row 13 [upstream-intended] C0 B0: gateway configured and persisted route identity helpers
- row 14 [upstream-intended] C0 B0: tool-search unwrap scope gate and delegate code_execution inheritance exemption
- row 16 [absorbed] C0 B2: compute-host turn isolation (supervisor, delta/control protocol, synthetic heavy turn, AC-4 certify harness)
- row 17 [fork-permanent] C15 B4: slash commands /undo and /redo (half-turn rewind with redo branch)
- row 18 [fork-permanent] C16 B5: slash command /branch (alias /fork) incl. Discord context-inheriting thread spawn
- row 19 [fork-permanent] C15 B5: slash command /merge (fold a branch summary into its parent session)
- row 20 [fork-permanent] C14 B4: slash command /fast (OpenAI Priority Processing / Anthropic Fast Mode toggle)
- row 21 [absorbed] C1 B1: discord free-response channels: scalar coercion + quoted-bot-mention exemption
- row 22 [upstream-intended] C1 B0: telegram intake sentinel makes silent inbound update drops visible
- row 23 [upstream-intended] C1 B0: cron refuses provably cross-vendor model/provider pairs at create/update time
- row 25 [upstream-intended] C2 B1: gateway runtime footer fork fields: provider_model, context_full, reasoning
- row 26 [upstream-intended] C17 B7: model/provider transitions announce once on the originating chat surface
- row 27 [upstream-intended] C15 B5: reasoning-effort-only changes announce with symmetric before/after identity
- row 28 [upstream-intended] C4 B0: Claude Code CLI subscription usage caps classify as a quota, not a transport fault
- row 29 [upstream-intended] C4 B1: model-provider plugin discovery never runs at import (lazy _PROVIDER_PREFIXES / URL map / CANONICAL_PROVIDERS / _PROVIDER_LABELS / _KNOWN_PROVIDER_NAMES)
- row 30 [upstream-intended] C16 B2 GONE1: provider-registry generation seam (hermes_cli/provider_seam.py): the nine provider-registry containers are copy-on-write facades, and refresh() triggers run before provider recognition (registry-pins v0.2 hot registration)
- row 31 [fork-permanent] C0 B2: gateway contracts accept the fork warm-client wire (session.create cache_scope, prompt.submit room) — frozen from pipecat-house-voice
- row 32 [upstream-intended] C7 B0: per-turn no-first-byte wall budget across the fallback chain (#1890 933500a32)
- row 33 [fork-permanent] C1 B0: relay deploy-drain sleep is credited against the no-first-byte wall budget (#1894 d4f54eae5)
- row 34 [upstream-intended] C1 B0: same-model wall-budget skip removed; budget cut carries lane/elapsed_s/pool_headers and banner class no_first_byte_budget (#1920 9c3d78e1f)
- row 36 [fork-permanent] C0 B1: confirmed long relay quota exhaustion advances the native fallback chain instead of sleeping (#1979 4c80b2a9b)
- row 37 [fork-permanent] C0 B3: kanban notify_suppress: withhold the home session's own close echo, incl. Discord threads (t_4c7da648 #1901, t_d654c294)
- row 38 [fork-permanent] C0 B3: kanban owner-wake: kanban events give the owning operator session a turn; one wake per event with the notifier (t_1ae0c35b, t_b1d26df7)
- row 39 [fork-permanent] C2 B3: kanban-wake-contract: one kanban event -> exactly N owner turns across notifier + owner-wake + notify_suppress (t_0ea2883c; #1901, #2019, #2021)
- row 40 [upstream-intended] C1 B1: HTTP-200 refusal floor: banner + route-changes log name the seat, route, and Anthropic stop_details category/explanation (t_5d79bfea, t_a123064d)
- row 41 [upstream-intended] C4 B2: delegation fallback_providers: auto / pinned-child chain contract
- row 42 [upstream-intended] C6 B1: internal-turn silence: a long reply beside a NO_REPLY line is delivered, not swallowed
- row 43 [upstream-intended] C2 B1: whatsapp opt-in gate: a display/behaviour key in whatsapp: never auto-enables the adapter; a dead writer's platforms entries are dropped on every status write (t_83ff59d4)
- row 44 [fork-permanent] C2 B0: model-switch registry pins: inline provider-PROFILE aliases switch to their profile; the picker binds ONE provider_seam snapshot per listing
- row 45 [upstream-intended] C3 B0: gateway persists the inbound platform_message_id on the user row (restart backfill / re-delivery dedupe authority)
- row 46 [fork-permanent] C1 B0: resume-pending guidance consumes the boot scheduler's per-session disposition (auto/always resumes continue, in-flight tool calls named)
- row 47 [fork-permanent] C1 B0: kanban PR acceptance gate: the human review lane (`human` / `human:<name>`) reads with the ambient login, never as a profile
- row 48 [upstream-intended] C2 B1: /queue verbs on every surface + /stop holds the queue + /queue run release + bare `rm` lists / `rm all` clears
- row 49 [fork-permanent] C1 B1: fallback banner: one cause record per failover, a timer never becomes the cause; relay seat/route/quota window carried onto every failover row (t_94a2b0e4)
- row 50 [fork-permanent] C3 B3: Fork slash shortcuts: /s -> /stop, /st -> /steer, /m -> /model, /r -> /reasoning (plus /q -> /queue) as registry aliases
- row 51 [fork-permanent] C5 B0: /goal continuation re-fires only after a turn that changed state (write-class tool call) or a human message; read-only/no-tool wakes leave the next nudge to the idle check-in (t_c4ac59ae)
- row 52 [fork-permanent] C4 B0: turn-lease flush window: an inbound while the previous turn still holds the turn lease (slot released, persist/deliver running) is queued, not dispatched; stale holder = invalidated, not superseded; a lease rejection holds the prompts queued behind it (t_d659b247)
- row 53 [upstream-intended] C1 B0: idle-TTL-evicted AIAgent closes its per-agent LCM context-engine clone (release_clients/close -> _shutdown_context_engine)
- row 54 [fork-permanent] C0 B2: LCM MessageStore.close() is mutually exclusive with every connection use (typed StoreClosed after close), and an AIAgent's context-engine shutdown requested mid-turn is deferred to the end of that turn
- row 55 [upstream-intended] C11 B10 GONE1: SessionDB periodic PASSIVE WAL checkpoint runs on its own connection, off SessionDB._lock
- row 56 [upstream-intended] C1 B0: cron claim heartbeats and fire_claim_fence ownership check run off _jobs_lock (sqlite mode)
- row 57 [upstream-intended] C1 B1: gateway GoalManager/LoopManager construction and get_meta never run on the event loop (executor hops in async defs)
- row 58 [upstream-intended] C0 B1: cron preflight caches primary-home profile_routes on the config files' stat signature
- row 59 [upstream-intended] C0 B2: gateway_health._safe_profile caches the active profile name per home key (no realpath per heartbeat)
- row 60 [upstream-intended] C0 B1: global LogRecord factory resolves the hermes home once per raw path (lru_cache), not per log record
- row 61 [upstream-intended] C1 B2 GONE4: Discord admission reuses one process-wide PairingStore; split-dir pairing migration runs once per (home, active) per process
- row 62 [upstream-intended] C1 B0: async-delegation registry: stamp-keyed read cache (shared read-only object, private copy for writers) and compaction of DELIVERED terminal outbox bodies
- row 63 [upstream-intended] C4 B2: kanban dispatcher tick hot path: memoised git toplevel/remotes per workspace, stat-keyed board-home config parse, fork-free macOS _pid_alive, orphan sweep once per window
- row 64 [upstream-intended] C1 B0: cron runtime-mirror flush is single-flight per process and double-checked under _jobs_lock (no herd re-reading jobs.json)
- row 66 [upstream-intended] C2 B0: a relay-summed prompt reading right after a usage-less reply is billed but never adopted as the context size (compressor, usage anchor, meter)
- row 68 [upstream-intended] C15 B10 GONE1: gateway sends the reply before post-turn hooks (/goal judge, loop tick) run; a goal stopped, paused, replaced or re-evaluated during the send or judge gets no stale continuation
- row 69 [upstream-intended] C21 B0: a command the busy path would reject (/model, /reasoning, /moa...) sent while /stop is still tearing the turn down waits (bounded 120 s) for the slot release and then runs on the idle path, instead of replying 'Agent is running, wait or /stop first'; a stop that outlives the bound gets an honest 'still finishing' reply
- row 70 [upstream-intended] C12 B3: /stop's durable user-stopped marker reads only the newest message row (get_messages latest=True limit=1), and every stop logs PHASE=stop_stages (per-stage time + default-pool queue) and rowid_s/store_s on PHASE=user_stopped
- row 71 [upstream-intended] C1 B0: busy /stop runs the async-delegation cancel off the event loop and fails open: a TimeoutError on state/async-delegations.lock no longer escapes /stop before the marker, adapter interrupt and slot release
- row 72 [upstream-intended] C6 B1: mark_user_stopped / clear_user_stopped persist with the single-entry routing UPSERT (_save_entry), not the whole-index rewrite plus sessions.json mirror; still durable before the method returns
- row 73 [upstream-intended] C5 B0: goal/loop orphan GC: a reset rotation (/new, /reset, suspended auto-reset, compression-exhausted reset) retires the replaced session's ACTIVE /goal and /loop as 'superseded', and an hourly reaper on the goal idle-wake watcher retires active rows that no routed key holds and that were idle >= goals.orphan_gc_days (default 7, 0 = off) as 'orphaned'; retire never deletes (/goal resume restores)
- row 74 [fork-permanent] C7 B1: /model <effort word> (and /m high, /m med --global) sets reasoning effort instead of switching model
- row 75 [fork-permanent] C4 B2: Claude relay lanes replay tool-call arguments in the provider's generated key order (send-path canonicalization keeps compact separators, drops sort_keys there); every other lane keeps upstream's sorted bytes; prompt_caching.keep_tool_arg_order: false sorts everywhere
- row 76 [upstream-intended] C12 B3: the gateway imports every first-party module at boot, before MCP discovery, so a checkout moved under it cannot mix code versions; HERMES_GATEWAY_BOOT_PRELOAD=0 turns it off
- row 77 [fork-permanent] C10 B17 GONE3: tui_gateway/server.py overrides of split-sibling helpers are re-read when upstream changes the sibling body
